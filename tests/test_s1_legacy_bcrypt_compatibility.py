"""Synthetic historical bcrypt fixtures; never use deployment hashes."""
import json

import pytest

from core.auth import AuthManager


# Generated with libxcrypt bcrypt ($2b$, cost 4, fixed test salt), using
# the full historical passwords. Both fixtures reproduce the historical
# 72-byte truncation, including a UTF-8 code point split at byte 72.
ASCII = "a" * 72 + "tail"
ASCII_HASH = "$2b$04$abcdefghijklmnopqrstuuBzzIgyKkz7xMWYSzkIjUSnxEQFQ0WNe"
UNICODE = "a" * 71 + "é-tail"
UNICODE_HASH = "$2b$04$abcdefghijklmnopqrstuuoVx8RufeJl2sf6nnK3ltb8OHjZZZsny"


def _manager(tmp_path, hashed):
    path = tmp_path / "auth.json"
    path.write_text(json.dumps({"username": "alice", "password_hash": hashed}))
    return AuthManager(str(path)), path


@pytest.mark.parametrize("password,hashed,equivalent,wrong", [
    (ASCII, ASCII_HASH, "a" * 72 + "different", "b" + ASCII[1:]),
    (UNICODE, UNICODE_HASH, "a" * 71 + "ê-other", "a" * 71 + "A"),
])
def test_legacy_long_login_and_change(tmp_path, password, hashed, equivalent, wrong):
    mgr, path = _manager(tmp_path, hashed)
    assert mgr.verify_password("alice", password)
    assert mgr.verify_password("alice", equivalent)
    assert not mgr.verify_password("alice", wrong)
    assert not mgr.verify_password("missing", password)
    assert not mgr.change_password("alice", password, "x" * 73)
    assert mgr.verify_password("alice", password)
    new = "z" * 72
    assert mgr.change_password("alice", password, new)
    assert not mgr.verify_password("alice", password)
    assert mgr.verify_password("alice", new)
    assert not mgr.verify_password("alice", new + "suffix")
    reopened = AuthManager(str(path))
    assert reopened.verify_password("alice", new)
    assert not reopened.verify_password("alice", new + "suffix")


def test_new_creation_and_reset_do_not_truncate(tmp_path):
    mgr = AuthManager(str(tmp_path / "auth.json"))
    assert not mgr.create_user("oversize", "é" * 37)
    assert "oversize" not in mgr.users
    assert mgr.create_user("admin", "admin-password", is_admin=True)
    assert mgr.create_user("bob", "é" * 36)
    assert mgr.verify_password("bob", "é" * 36)
    assert not mgr.verify_password("bob", "é" * 36 + "x")
    assert not mgr.reset_user_password("bob", "x" * 73, "admin")
    assert mgr.verify_password("bob", "é" * 36)
    assert mgr.reset_user_password("bob", "y" * 72, "admin")
    assert mgr.verify_password("bob", "y" * 72)
    assert not mgr.verify_password("bob", "y" * 73)
