from types import SimpleNamespace

import pytest


def test_effective_storage_owner_matrix(monkeypatch):
    from src.owner_identity import DEFAULT_LOCAL_OWNER, effective_storage_owner

    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    assert effective_storage_owner(None) is None
    assert effective_storage_owner("") is None
    assert effective_storage_owner("alice") == "alice"
    for sentinel in ("api", "demo", "system", "internal-tool"):
        assert effective_storage_owner(sentinel) is None
        assert effective_storage_owner(f" {sentinel.upper()} ") is None

    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert effective_storage_owner(None) == DEFAULT_LOCAL_OWNER
    assert effective_storage_owner("") == DEFAULT_LOCAL_OWNER
    assert effective_storage_owner("admin") == "admin"
    for sentinel in ("api", "demo", "system", "internal-tool"):
        assert effective_storage_owner(sentinel) is None


def test_storage_owner_for_request_uses_api_token_owner(monkeypatch):
    from src.auth_helpers import storage_owner_for_request

    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    request = SimpleNamespace(
        state=SimpleNamespace(
            current_user="api",
            api_token=True,
            api_token_owner="alice",
        )
    )

    assert storage_owner_for_request(request) == "alice"


@pytest.mark.parametrize("sentinel", ["api", "demo", "system", "internal-tool"])
def test_storage_owner_for_request_rejects_request_sentinel(monkeypatch, sentinel):
    from src.auth_helpers import storage_owner_for_request

    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    request = SimpleNamespace(
        state=SimpleNamespace(
            current_user=sentinel,
            api_token=sentinel == "api",
            api_token_owner=None,
        )
    )

    assert storage_owner_for_request(request) is None


def test_storage_owner_for_request_uses_default_local_when_auth_disabled(monkeypatch):
    from src.auth_helpers import storage_owner_for_request
    from src.owner_identity import DEFAULT_LOCAL_OWNER

    monkeypatch.setenv("AUTH_ENABLED", "false")
    request = SimpleNamespace(state=SimpleNamespace(current_user=None))

    assert storage_owner_for_request(request) == DEFAULT_LOCAL_OWNER


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, False),
        ("", False),
        ("true", False),
        ("0", False),
        ("false", True),
        ("FALSE", True),
        (" false ", True),
    ],
)
def test_auth_disabled_parser_is_centralized(monkeypatch, value, expected):
    from src.owner_identity import auth_disabled

    if value is None:
        monkeypatch.delenv("AUTH_ENABLED", raising=False)
    else:
        monkeypatch.setenv("AUTH_ENABLED", value)

    assert auth_disabled() is expected


def test_default_local_owner_is_reserved_auth_name_but_valid_storage_owner():
    from src.owner_identity import (
        DEFAULT_LOCAL_OWNER,
        REQUEST_SENTINEL_OWNERS,
        RESERVED_AUTH_USERNAMES,
        effective_storage_owner,
        is_default_local_owner,
    )

    assert DEFAULT_LOCAL_OWNER in RESERVED_AUTH_USERNAMES
    assert DEFAULT_LOCAL_OWNER not in REQUEST_SENTINEL_OWNERS
    assert effective_storage_owner(DEFAULT_LOCAL_OWNER, auth_is_disabled=False) == DEFAULT_LOCAL_OWNER
    assert effective_storage_owner(DEFAULT_LOCAL_OWNER, auth_is_disabled=True) == DEFAULT_LOCAL_OWNER
    assert is_default_local_owner(f" {DEFAULT_LOCAL_OWNER.upper()} ")


@pytest.mark.parametrize(
    "auth_enabled,chat_owner,owner,expected",
    [
        ("false", None, "", True),
        ("false", "", "", True),
        ("true", None, "", False),
        ("true", "", "", False),
        ("false", "alice", "alice", True),
        ("true", "alice", "alice", True),
        ("false", None, "alice", False),
        ("false", "alice", "", False),
        ("false", "alice", "bob", False),
        ("true", "Alice", "alice", False),
        ("false", "internal-tool", "internal-tool", False),
    ],
)
def test_chat_origin_owner(monkeypatch, auth_enabled, chat_owner, owner, expected):
    from src.owner_identity import matches_chat_origin_owner

    monkeypatch.setenv("AUTH_ENABLED", auth_enabled)

    assert matches_chat_origin_owner(chat_owner, owner) is expected


def test_local_storage_owner_is_distinct_from_a_legacy_chat(monkeypatch):
    from src.owner_identity import DEFAULT_LOCAL_OWNER, matches_chat_origin_owner

    monkeypatch.setenv("AUTH_ENABLED", "false")
    assert matches_chat_origin_owner(DEFAULT_LOCAL_OWNER, DEFAULT_LOCAL_OWNER)
    assert not matches_chat_origin_owner(DEFAULT_LOCAL_OWNER, "")
    assert not matches_chat_origin_owner(None, DEFAULT_LOCAL_OWNER)
