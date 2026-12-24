"""A real administrator in a disposable auth store, with authentication enabled."""
import secrets

import pytest


@pytest.fixture
def security_admin(tmp_path, monkeypatch):
    from core.auth import AuthManager
    private = tmp_path / "server"
    private.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # Redirect only storage. Password hashing and the production admin check
    # remain real. Restored automatically after the requesting test.
    monkeypatch.setattr(AuthManager.__init__, "__defaults__", (str(private / "auth.json"),))
    monkeypatch.setenv("AUTH_ENABLED", "true")
    assert AuthManager().setup("alice", secrets.token_urlsafe(32))
    assert AuthManager().is_admin("alice")
    return workspace


def signed_chat_session(owner, session_id, *, history=()):
    """Build a verified historical grant through the server signing path."""
    from core.models import ChatMessage, Session
    from src.tool_approval_scopes import stamp_chat_session_grant

    card = {'kind': 'tool_approval', 'approval_id': 'resolved-fixture',
            'resolved': 'approve', 'session_id': session_id}
    stamp_chat_session_grant(card, session_id, 'approve')
    messages = [*history]
    if not messages:
        messages.append(ChatMessage('user', 'Review the fixture.'))
    messages.append(ChatMessage('assistant', 'Fixture approval resolved.',
                                {'tool_events': [{'ask_user': card}]}))
    return Session(id=session_id, name='Approval fixture', endpoint_url='http://test',
                   model='fixture', owner=owner, history=messages)
