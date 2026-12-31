"""API tokens are checked with bcrypt once, off the event loop, and die on revocation."""

import asyncio
import threading
from types import SimpleNamespace

import bcrypt
import httpx
import pytest

from tests.test_token_cache_atomic_swap import _row, _seed, app_module  # noqa: F401

TOKEN = "ody_" + "a" * 43
OTHER = "ody_" + "a" * 42 + "b"  # same prefix, different token
HASH = bcrypt.hashpw(TOKEN.encode(), bcrypt.gensalt(4)).decode()


@pytest.fixture
def api(app_module, monkeypatch, tmp_path):  # noqa: F811
    checks = []
    real = bcrypt.checkpw
    hooks = SimpleNamespace(during_check=lambda: None)

    def checkpw(token, hashed):
        checks.append(threading.current_thread() is threading.main_thread())
        result = real(token, hashed)
        hooks.during_check()
        return result

    monkeypatch.setattr(app_module, "_bcrypt", SimpleNamespace(checkpw=checkpw))
    monkeypatch.setattr(app_module, "DATA_DIR", str(tmp_path))
    app_module.app.state.auth_manager = app_module.auth_manager

    def grant(*tokens):
        _seed(app_module, [_row(TOKEN[:8], tid, hashed) for tid, hashed in tokens])
        app_module.app.state.invalidate_token_cache()

    async def match(token=TOKEN):
        entry = await app_module._match_api_token(token)
        return entry and entry[0]

    grant(("t1", HASH))
    return SimpleNamespace(app=app_module, checks=checks, hooks=hooks, grant=grant, match=match)


async def test_a_token_is_hashed_once_and_never_on_the_event_loop(api):
    assert [await api.match() for _ in range(5)] == ["t1"] * 5
    assert api.checks == [False]


async def test_a_wrong_token_with_a_known_prefix_is_always_rejected(api):
    assert await api.match() == "t1"
    assert [await api.match(OTHER) for _ in range(2)] == [None, None]


async def test_revoking_a_verified_token_takes_effect_on_the_next_request(api):
    assert await api.match() == "t1"

    api.grant()

    assert await api.match() is None


async def test_a_token_revoked_while_being_checked_is_rejected(api):
    api.hooks.during_check = lambda: api.grant()

    assert await api.match() is None


async def test_one_invalidation_causes_one_reload(api):
    assert await api.match() == "t1"
    loaded = api.app._token_cache

    assert await api.match() == "t1"
    assert api.app._token_cache is loaded


async def test_a_scope_change_replaces_the_verified_entry(api):
    assert await api.match() == "t1"
    _seed(api.app, [_row(TOKEN[:8], "t1", HASH, scopes="memory")])
    api.app.app.state.invalidate_token_cache()

    assert (await api.app._match_api_token(TOKEN))[3] == ["memory"]


async def test_other_requests_run_while_a_token_is_checked(api):
    release = threading.Event()
    api.hooks.during_check = lambda: release.wait(5)

    checking = asyncio.create_task(api.match())
    while not api.checks:
        await asyncio.sleep(0.001)
    assert not checking.done()
    release.set()

    assert await checking == "t1"


async def test_the_middleware_accepts_and_then_refuses_a_revoked_token(api):
    transport = httpx.ASGITransport(app=api.app.app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        accepted = await client.get("/api/tokens", headers=headers)
        api.grant()
        refused = await client.get("/api/tokens", headers=headers)

    assert accepted.status_code == 403  # authenticated, but tokens may not manage tokens
    assert (refused.status_code, refused.json()) == (401, {"error": "Invalid API token"})


async def test_a_change_made_by_another_process_is_noticed(api, monkeypatch, tmp_path):
    import core.auth

    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    api.app.app.state.invalidate_token_cache()
    assert await api.match() == "t1"

    _seed(api.app, [])
    assert await api.match() == "t1"  # nobody said so yet
    monkeypatch.setattr(core.auth, "_TOKEN_CACHE_INVALIDATOR", None)  # as in the other process
    core.auth.invalidate_token_cache()

    assert await api.match() is None


async def test_a_token_that_the_agent_deletes_is_refused_on_the_next_request(api, monkeypatch, tmp_path):
    import json

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import core.database
    from src.agent_tools.admin_tools import do_manage_tokens

    engine = create_engine(f"sqlite:///{tmp_path / 'tokens.db'}")
    core.database.ApiToken.__table__.create(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(core.database, "SessionLocal", sessions)
    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    with sessions() as db:
        db.add(core.database.ApiToken(id="t1", owner="alice", name="phone", token_hash=HASH,
                                      token_prefix=TOKEN[:8], is_active=True))
        db.commit()
    assert await api.match() == "t1"

    _seed(api.app, [])  # what the app reads once the row is gone
    missing = await do_manage_tokens(json.dumps({"action": "delete", "token_id": "other"}))
    assert missing["exit_code"] == 1
    assert await api.match() == "t1"
    deleted = await do_manage_tokens(json.dumps({"action": "delete", "token_id": "t1"}))

    assert deleted["exit_code"] == 0
    assert await api.match() is None
