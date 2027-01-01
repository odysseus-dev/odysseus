"""The canonical card exposes an exact operation that the store can redeem."""

import pytest

from src.tool_approvals import tool_approval_store
from tests.test_compact_gate_approval import _cards, _gated_run


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


def test_the_card_names_the_exact_sealed_call_the_store_holds(monkeypatch):
    run, created = _gated_run(monkeypatch)
    card, = _cards(run)
    assert card['approval_id'] in created and card['session_id'] == run.session_id
    assert [(option['value'], option['label']) for option in card['options']] == [
        ('approve_task', 'Allow once'),
        ('deny', 'Deny'),
    ]

    pending = tool_approval_store.peek(card['approval_id'])
    assert (pending.tool_name, pending.content) == (card['action']['tool'], card['action']['content'])
    assert card['action']['digest'] == pending.digest[:16]
    assert pending.owner == 'alice' and pending.session_id == run.session_id
