"""The canonical card exposes an exact operation that the store can redeem."""

from src.tool_approvals import tool_approval_store
from tests.test_compact_gate_approval import _cards, _gated_run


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
