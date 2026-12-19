"""Discovery results must only persist against the configuration that produced them.

Every test drives the real `_refresh_caches_bg` closure and the real route
handlers against a real SQLite database (the application's own SQLAlchemy
models, `EncryptedText` credential column included). Only the provider's
`/models` response is faked, behind deterministic threading barriers, so the
"probe in flight" window is exact rather than timing-dependent.

Invariants covered:
  * the discovery identity is captured before any network I/O and carried
    through publication unchanged;
  * publication is a single conditional UPDATE against that identity;
  * replacing a configuration invalidates its inventory atomically, even when
    the previously stored inventory was already NULL;
  * a rejected publication answers from the current row, not the snapshot.
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import core.database as dbmod
import routes.model_routes as model_routes


PORT_A = 9101
PORT_B = 9201
BASE_A = f"http://127.0.0.1:{PORT_A}/v1"
BASE_B = f"http://127.0.0.1:{PORT_B}/v1"
MODELS_A = ["alpha-1", "alpha-2"]
MODELS_B = ["beta-1"]
KEY_A = "key-one"
KEY_B = "key-two"


class _Provider:
    """Deterministic provider fixture with a releasable barrier per endpoint."""

    def __init__(self):
        self._release = {}
        self._entered = {}
        self._lock = threading.Lock()
        self.calls = []

    def gate(self, port):
        """Block the next probe of `port` until `release(port)` is called."""
        with self._lock:
            self._release[port] = threading.Event()
            self._entered[port] = threading.Event()

    def entered(self, port, timeout=5.0):
        assert self._entered[port].wait(timeout), f"probe of port {port} never started"

    def release(self, port):
        self._release[port].set()

    def __call__(self, base, api_key=None, timeout=5):
        port = PORT_A if str(PORT_A) in base else PORT_B if str(PORT_B) in base else None
        if port is None:
            raise AssertionError(f"unexpected probe target: {base}")
        self.calls.append((port, api_key))
        if port in self._release:
            self._entered[port].set()
            if not self._release[port].wait(10):
                raise RuntimeError("barrier timeout")
        return list(MODELS_A if port == PORT_A else MODELS_B)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Real SQLite database + real model routes, isolated per test."""
    engine = create_engine(f"sqlite:///{tmp_path / 'discovery.db'}")
    dbmod.Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    monkeypatch.setattr(model_routes, "SessionLocal", session_factory)
    monkeypatch.setenv("AUTH_ENABLED", "false")

    provider = _Provider()
    monkeypatch.setattr(model_routes, "_probe_endpoint", provider)
    monkeypatch.setattr(model_routes, "_probe_single_model", lambda *a, **k: {"status": "ok"})
    monkeypatch.setattr(model_routes, "_is_chat_model", lambda _model: True)
    monkeypatch.setattr(model_routes, "require_admin", lambda _request: None)

    router = model_routes.setup_model_routes(model_discovery=None)
    app = FastAPI()
    app.include_router(router)
    app.state.auth_manager = None
    client = TestClient(app)

    def add_endpoint(**overrides):
        values = dict(
            id="ep1",
            name="EP",
            base_url=BASE_A,
            api_key=KEY_A,
            is_enabled=True,
            cached_models=None,
        )
        values.update(overrides)
        session = session_factory()
        try:
            session.add(dbmod.ModelEndpoint(**values))
            session.commit()
        finally:
            session.close()
        return values["id"]

    def read(endpoint_id):
        session = session_factory()
        try:
            row = (
                session.query(dbmod.ModelEndpoint)
                .filter(dbmod.ModelEndpoint.id == endpoint_id)
                .first()
            )
            if row is None:
                return None
            return {
                "base_url": row.base_url,
                "api_key": row.api_key,
                "is_enabled": row.is_enabled,
                "cached_models": json.loads(row.cached_models) if row.cached_models else None,
                "pinned_models": json.loads(row.pinned_models) if row.pinned_models else None,
                "hidden_models": json.loads(row.hidden_models) if row.hidden_models else None,
            }
        finally:
            session.close()

    yield {
        "client": client,
        "router": router,
        "provider": provider,
        "add_endpoint": add_endpoint,
        "read": read,
        "session": session_factory,
    }
    engine.dispose()


def _refresh(env, force=True):
    done = env["router"]._refresh_caches_bg(force=force)
    assert done is not None
    return done


def _url(endpoint_id):
    return f"/api/model-endpoints/{endpoint_id}"


# ── rotation during an in-flight probe ───────────────────────────────────


@pytest.mark.parametrize("path", ["manual", "single", "bulk", "duplicate"])
def test_credential_rotation_during_probe_is_rejected(env, path):
    """A probe that started under credential A must not publish under B."""
    endpoint_id = env["add_endpoint"](
        cached_models=json.dumps(["old"]), hidden_models=json.dumps(["hide"])
    )
    env["provider"].gate(PORT_A)
    client = env["client"]
    url = _url(endpoint_id)

    def run():
        if path == "single":
            return client.get(url + "/probe")
        if path == "bulk":
            return client.get("/api/probe")
        if path == "duplicate":
            return client.post(
                "/api/model-endpoints",
                data=dict(name="EP", base_url=BASE_A, api_key=KEY_A, require_models="true"),
            )
        return client.get(url + "/models?refresh=true")

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(run)
        try:
            env["provider"].entered(PORT_A)
            assert env["provider"].calls[0][1] == KEY_A
            assert client.patch(url, json={"api_key": KEY_B}).status_code == 200
            assert env["read"](endpoint_id)["cached_models"] is None
        finally:
            env["provider"].release(PORT_A)
        response = future.result(10)

    row = env["read"](endpoint_id)
    assert response.status_code == 200
    assert row["api_key"] == KEY_B
    assert row["cached_models"] is None, "stale inventory was published under the new credential"
    assert row["hidden_models"] == ["hide"]


def test_url_change_during_background_refresh_is_rejected(env):
    endpoint_id = env["add_endpoint"](cached_models=json.dumps(["old"]))
    env["provider"].gate(PORT_A)

    done = _refresh(env)
    env["provider"].entered(PORT_A)

    assert env["client"].patch(_url(endpoint_id), json={"base_url": BASE_B}).status_code == 200
    env["provider"].release(PORT_A)
    assert done.wait(10)

    row = env["read"](endpoint_id)
    assert row["base_url"] == BASE_B
    assert row["cached_models"] != MODELS_A, "provider A's inventory was published onto provider B"


def test_credential_change_during_background_refresh_is_rejected(env):
    endpoint_id = env["add_endpoint"](cached_models=json.dumps(["old"]))
    env["provider"].gate(PORT_A)

    done = _refresh(env)
    env["provider"].entered(PORT_A)

    assert env["client"].patch(_url(endpoint_id), json={"api_key": KEY_B}).status_code == 200
    env["provider"].release(PORT_A)
    assert done.wait(10)

    row = env["read"](endpoint_id)
    assert row["api_key"] == KEY_B
    assert row["cached_models"] != MODELS_A


def test_provider_auth_change_during_refresh_is_rejected(env):
    endpoint_id = env["add_endpoint"](provider_auth_id="auth-1")
    env["provider"].gate(PORT_A)

    done = _refresh(env)
    env["provider"].entered(PORT_A)

    session = env["session"]()
    try:
        row = session.query(dbmod.ModelEndpoint).filter(dbmod.ModelEndpoint.id == endpoint_id).first()
        row.provider_auth_id = "auth-2"
        session.commit()
    finally:
        session.close()

    env["provider"].release(PORT_A)
    assert done.wait(10)
    assert env["read"](endpoint_id)["cached_models"] != MODELS_A


def test_newer_configuration_result_survives_older_in_flight_result(env):
    """The reported scenario: A's delayed response must not clobber B's inventory."""
    endpoint_id = env["add_endpoint"]()
    env["provider"].gate(PORT_A)

    done = _refresh(env)
    env["provider"].entered(PORT_A)

    assert env["client"].patch(_url(endpoint_id), json={"base_url": BASE_B}).status_code == 200

    refreshed = env["client"].get(_url(endpoint_id) + "/models", params={"refresh": "true"})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.headers.get("X-Model-Refresh-Status") == "refreshed"
    assert [m["id"] for m in refreshed.json()] == MODELS_B

    env["provider"].release(PORT_A)
    assert done.wait(10)
    assert env["read"](endpoint_id)["cached_models"] == MODELS_B


def test_obsolete_result_arriving_after_newer_result_is_rejected(env):
    endpoint_id = env["add_endpoint"](cached_models=json.dumps(MODELS_B))
    env["provider"].gate(PORT_A)

    done = _refresh(env)
    env["provider"].entered(PORT_A)

    assert env["client"].patch(_url(endpoint_id), json={"base_url": BASE_B}).status_code == 200
    assert env["client"].get(
        _url(endpoint_id) + "/models", params={"refresh": "true"}
    ).headers.get("X-Model-Refresh-Status") == "refreshed"

    env["provider"].release(PORT_A)
    assert done.wait(10)
    assert env["read"](endpoint_id)["cached_models"] == MODELS_B


def test_rejected_manual_refresh_answers_from_current_state(env):
    """A rejected publication must not return the obsolete inventory it dropped."""
    endpoint_id = env["add_endpoint"](cached_models=json.dumps(["old"]))
    env["provider"].gate(PORT_A)
    client = env["client"]
    url = _url(endpoint_id)

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(client.get, url + "/models?refresh=true")
        try:
            env["provider"].entered(PORT_A)
            assert client.patch(url, json={"base_url": BASE_B}).status_code == 200
            assert client.get(url + "/models", params={"refresh": "true"}).status_code == 200
        finally:
            env["provider"].release(PORT_A)
        response = future.result(10)

    assert response.status_code == 200
    assert response.headers.get("X-Model-Refresh-Status") == "stale-config"
    assert env["read"](endpoint_id)["cached_models"] == MODELS_B
    assert "old" not in [item["id"] for item in response.json()]


# ── deletion / disablement ───────────────────────────────────────────────


def test_endpoint_deleted_during_refresh_is_not_resurrected(env):
    endpoint_id = env["add_endpoint"]()
    env["provider"].gate(PORT_A)

    done = _refresh(env)
    env["provider"].entered(PORT_A)

    assert env["client"].delete(_url(endpoint_id)).status_code == 200
    env["provider"].release(PORT_A)
    assert done.wait(10)
    assert env["read"](endpoint_id) is None


def test_endpoint_disabled_during_refresh_keeps_its_own_inventory(env):
    endpoint_id = env["add_endpoint"]()
    env["provider"].gate(PORT_A)

    done = _refresh(env)
    env["provider"].entered(PORT_A)

    assert env["client"].patch(_url(endpoint_id), json={"is_enabled": False}).status_code == 200
    env["provider"].release(PORT_A)
    assert done.wait(10)

    row = env["read"](endpoint_id)
    assert row["is_enabled"] is False
    assert row["cached_models"] == MODELS_A, "disabling must not lose the discovered inventory"


def test_disabled_endpoint_is_not_refreshed(env):
    endpoint_id = env["add_endpoint"](is_enabled=False)
    assert _refresh(env).wait(10)
    assert env["provider"].calls == []
    assert env["read"](endpoint_id)["cached_models"] is None


# ── failure / preservation semantics ─────────────────────────────────────


def test_transient_failure_keeps_last_known_good_inventory(env, monkeypatch):
    endpoint_id = env["add_endpoint"](cached_models=json.dumps(["keep-1"]))

    def boom(base, api_key=None, timeout=5):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(model_routes, "_probe_endpoint", boom)
    assert _refresh(env).wait(10)
    assert env["read"](endpoint_id)["cached_models"] == ["keep-1"]


def test_unchanged_configuration_still_publishes(env):
    endpoint_id = env["add_endpoint"]()
    assert _refresh(env).wait(10)
    assert env["read"](endpoint_id)["cached_models"] == MODELS_A


def test_refresh_preserves_allowlist_visibility_and_selection(env):
    endpoint_id = env["add_endpoint"](
        cached_models=json.dumps(["stale-1"]),
        pinned_models=json.dumps(["deploy-1"]),
        hidden_models=json.dumps(["bad-1"]),
        is_enabled=True,
    )
    assert _refresh(env).wait(10)

    row = env["read"](endpoint_id)
    assert row["cached_models"] == MODELS_A
    assert row["pinned_models"] == ["deploy-1"]
    assert row["hidden_models"] == ["bad-1"]
    assert row["is_enabled"] is True


def test_refresh_preserves_explicitly_empty_allowlist(env):
    endpoint_id = env["add_endpoint"](pinned_models="[]")
    assert _refresh(env).wait(10)
    assert env["read"](endpoint_id)["pinned_models"] == []


@pytest.mark.parametrize(
    "change,expected_models",
    [
        ({"base_url": BASE_B}, MODELS_B),
        ({"api_key": KEY_B}, MODELS_A),
    ],
    ids=["url", "credential"],
)
def test_config_change_clears_inventory_and_reenables_discovery(env, change, expected_models):
    endpoint_id = env["add_endpoint"](cached_models=json.dumps(MODELS_A))

    assert env["client"].patch(_url(endpoint_id), json=change).status_code == 200
    assert env["read"](endpoint_id)["cached_models"] is None

    assert _refresh(env).wait(10)
    assert env["read"](endpoint_id)["cached_models"] == expected_models


def test_non_identity_patch_keeps_inventory(env):
    endpoint_id = env["add_endpoint"](cached_models=json.dumps(MODELS_A))
    assert env["client"].patch(_url(endpoint_id), json={"name": "Renamed"}).status_code == 200
    assert env["read"](endpoint_id)["cached_models"] == MODELS_A


# ── invalidation edge cases ──────────────────────────────────────────────


def test_config_change_invalidates_even_when_inventory_was_already_null(env):
    """SQLAlchemy omits an unchanged NULL, so the invalidation must be forced."""
    endpoint_id = env["add_endpoint"](cached_models=None)
    engine = env["session"].kw["bind"]
    entered = threading.Event()
    release = threading.Event()

    def pause_before_update(conn, cursor, statement, params, context, many):
        if statement.startswith("UPDATE model_endpoints SET") and "base_url=" in statement.partition(" WHERE ")[0]:
            entered.set()
            assert release.wait(10)

    event.listen(engine, "before_cursor_execute", pause_before_update)
    try:
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(
                lambda: env["client"].patch(_url(endpoint_id), json={"base_url": BASE_B})
            )
            try:
                assert entered.wait(5)
                # Discovery completes while the PATCH's UPDATE is still pending.
                assert _refresh(env).wait(6)
                assert env["read"](endpoint_id)["cached_models"] == MODELS_A
            finally:
                release.set()
            assert future.result(10).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", pause_before_update)

    row = env["read"](endpoint_id)
    assert row["base_url"] == BASE_B
    assert row["cached_models"] is None, "the pending PATCH dropped the inventory invalidation"


def test_background_refresh_never_reads_the_credential_separately(env):
    """The identity must come from one row image, not two separate reads.

    A standalone `SELECT id, api_key FROM model_endpoints` is the split read
    that let a rotation between the two statements pair the old plaintext
    (used for the probe) with the new ciphertext (used for the guard).
    """
    env["add_endpoint"]()
    engine = env["session"].kw["bind"]
    split_reads = []

    def watch(conn, cursor, statement, params, context, many):
        normalized = " ".join(statement.split()).upper()
        if normalized.startswith("SELECT ID, API_KEY FROM MODEL_ENDPOINTS"):
            split_reads.append(normalized)

    event.listen(engine, "before_cursor_execute", watch)
    try:
        assert _refresh(env).wait(10)
    finally:
        event.remove(engine, "before_cursor_execute", watch)

    assert split_reads == [], f"credential read separately from the endpoint row: {split_reads}"


def test_duplicate_registration_reads_the_endpoint_once_before_probing(env, monkeypatch):
    """The probe arguments and the publication guard must come from one read.

    A second lookup between selection and discovery let a concurrent PATCH
    change the row in between, pairing the old network arguments with the new
    guard.
    """
    env["add_endpoint"]()
    engine = env["session"].kw["bind"]
    reads_before_probe = []
    probe_started = threading.Event()

    def count_reads(conn, cursor, statement, params, context, many):
        if (
            statement.lstrip().upper().startswith("SELECT")
            and "FROM model_endpoints" in statement
            and not probe_started.is_set()
        ):
            reads_before_probe.append(statement)

    real_probe = model_routes._probe_endpoint

    def probe(*args, **kwargs):
        probe_started.set()
        return real_probe(*args, **kwargs)

    monkeypatch.setattr(model_routes, "_probe_endpoint", probe)
    event.listen(engine, "before_cursor_execute", count_reads)
    try:
        assert env["client"].post(
            "/api/model-endpoints",
            data=dict(name="EP", base_url=BASE_A, api_key=KEY_A, require_models="true"),
        ).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", count_reads)

    assert len(reads_before_probe) == 1, (
        f"endpoint read {len(reads_before_probe)} times before the probe; "
        "the probe arguments and the publication guard must come from one read"
    )


def test_duplicate_registration_url_change_during_probe_is_rejected(env):
    """The probe arguments and the publication guard must describe one config."""
    endpoint_id = env["add_endpoint"](cached_models=json.dumps(["previous"]))
    env["provider"].gate(PORT_A)
    client = env["client"]

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(
            lambda: client.post(
                "/api/model-endpoints",
                data=dict(name="EP", base_url=BASE_A, api_key=KEY_A, require_models="true"),
            )
        )
        try:
            env["provider"].entered(PORT_A)
            assert env["provider"].calls == [(PORT_A, KEY_A)]
            assert client.patch(_url(endpoint_id), json={"base_url": BASE_B}).status_code == 200
            assert env["read"](endpoint_id)["cached_models"] is None
        finally:
            env["provider"].release(PORT_A)
        response = future.result(10)

    assert response.status_code == 200
    row = env["read"](endpoint_id)
    assert row["base_url"] == BASE_B
    assert row["cached_models"] != MODELS_A, "provider A's inventory was published onto provider B"


def test_unrelated_writer_succeeds_during_registration_probe(env):
    """No write lock may be held while waiting on the provider."""
    import sqlite3

    endpoint_id = env["add_endpoint"](api_key=None)
    env["add_endpoint"](id="other", name="Other", base_url=BASE_B)
    env["provider"].gate(PORT_A)
    engine = env["session"].kw["bind"]

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(
            lambda: env["client"].post(
                "/api/model-endpoints",
                data=dict(name="EP", base_url=BASE_A, api_key=KEY_A, require_models="true"),
            )
        )
        try:
            env["provider"].entered(PORT_A)
            independent = sqlite3.connect(engine.url.database, timeout=0.2)
            try:
                independent.execute("UPDATE model_endpoints SET name='unrelated' WHERE id='other'")
                independent.commit()
            finally:
                independent.close()
        finally:
            env["provider"].release(PORT_A)
        assert future.result(10).status_code == 200

    row = env["read"](endpoint_id)
    assert row["api_key"] == KEY_A
    assert row["cached_models"] == MODELS_A


def test_failed_refresh_after_config_change_returns_current_inventory(env, monkeypatch):
    """A failed probe must not return the superseded configuration's inventory."""
    endpoint_id = env["add_endpoint"](cached_models=json.dumps(["old"]))
    env["provider"].gate(PORT_A)

    real_probe = model_routes._probe_endpoint

    def probe(base, *args, **kwargs):
        ids = real_probe(base, *args, **kwargs)
        return [] if str(PORT_A) in base else ids

    monkeypatch.setattr(model_routes, "_probe_endpoint", probe)
    url = _url(endpoint_id)

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(env["client"].get, url + "/models?refresh=true")
        try:
            env["provider"].entered(PORT_A)
            assert env["client"].patch(url, json={"base_url": BASE_B}).status_code == 200
            assert env["client"].get(url + "/models", params={"refresh": "true"}).status_code == 200
        finally:
            env["provider"].release(PORT_A)
        response = future.result(10)

    assert response.headers.get("X-Model-Refresh-Status") == "failed"
    assert [item["id"] for item in response.json()] == MODELS_B
    assert env["read"](endpoint_id)["cached_models"] == MODELS_B


def test_duplicate_registration_adding_credential_invalidates_inventory(env):
    endpoint_id = env["add_endpoint"](api_key=None, cached_models=json.dumps(["previous"]))

    response = env["client"].post(
        "/api/model-endpoints",
        data=dict(name="EP", base_url=BASE_A, api_key=KEY_B),
    )
    assert response.status_code == 200 and response.json().get("existing")

    row = env["read"](endpoint_id)
    assert row["api_key"] == KEY_B
    assert row["cached_models"] is None, "inventory from the credential-less configuration survived"
    assert env["provider"].calls == [], "cheap registration must not probe the provider"
