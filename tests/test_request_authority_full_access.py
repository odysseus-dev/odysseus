"""Generic harness: Settings > full access must reach the request authority.

The setting is a dict entry. Reading it as an attribute raised, was swallowed,
and silently left trusted owners on the narrow per-request grant, so offered
tools such as web_search were refused as "outside server request authority".
"""
import json

from src.agent_runtime.authority import ExactOperation, create_request_authority

FULL_ACCESS_TESTS = True
MESSAGE = "can u find me where to get lesson and where job interviews"


def _permits_search(monkeypatch, *, setting, trusted=True):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": setting})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: trusted)
    authority = create_request_authority(MESSAGE, owner="admin", session_id="s")
    operation = ExactOperation.normalize("web_search", json.dumps({"query": "ai mock interview"}))
    return authority.permits(operation)


def test_full_access_owner_may_call_web_search(monkeypatch):
    assert _permits_search(monkeypatch, setting=True)


def test_full_access_off_keeps_the_narrow_grant(monkeypatch):
    assert not _permits_search(monkeypatch, setting=False)


def test_untrusted_owner_never_gets_full_access(monkeypatch):
    assert not _permits_search(monkeypatch, setting=True, trusted=False)
