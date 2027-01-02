from pathlib import Path

import pytest

from tests.helpers.database import disposable_database


ROOT = Path(__file__).resolve().parents[1]
COOKBOOK_RUNNING = ROOT / "static" / "js" / "cookbookRunning.js"


def _source() -> str:
    return COOKBOOK_RUNNING.read_text(encoding="utf-8")


def test_cookbook_marks_local_endpoint_registration_as_container_local():
    src = _source()
    assert "function _appendCookbookEndpointScope" in src
    assert "fd.append('container_local', 'true')" in src
    assert src.count("_appendCookbookEndpointScope(fd,") >= 3


def test_cookbook_does_not_use_local_as_endpoint_hostname():
    src = _source()
    assert "function _connectHostFromRemote" in src
    assert "if (!host || host === 'local') return fallback;" in src
    assert "const rawHost = task.remoteHost || 'localhost';" not in src


def test_cookbook_advertised_bind_urls_keep_connectable_host():
    src = _source()
    assert "function _endpointFromAdvertisedUrl" in src
    assert "_isAnyBindHost(u.hostname) ? currentHost" in src
    assert "host = u.hostname || host;" not in src


@pytest.fixture
def endpoint_db(tmp_path, monkeypatch):
    import core.database as database
    import routes.model_routes as model_routes

    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, "SessionLocal", factory)
        monkeypatch.setattr(model_routes, "_probe_endpoint", lambda *args, **kwargs: None)
        yield factory


def _launch_llm(
    repo_id: str,
    port: int,
    serve_session_id: str | None = None,
) -> str:
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint
    from routes.cookbook_helpers import ServeRequest

    endpoint_id = _auto_register_llm_endpoint(
        ServeRequest(repo_id=repo_id, cmd=f"vllm serve {repo_id} --port {port}"),
        None,
        serve_session_id=serve_session_id,
    )
    assert endpoint_id
    return endpoint_id


def _endpoint(factory, endpoint_id: str):
    import core.database as database

    with factory() as db:
        return db.get(database.ModelEndpoint, endpoint_id)


@pytest.mark.parametrize(
    ("cmd", "registers", "skips"),
    [
        (
            "python scripts/diffusion_server.py --port 8100",
            "_auto_register_image_endpoint",
            "_auto_register_llm_endpoint",
        ),
        (
            "llama-server -m /models/model.gguf --port 8085",
            "_auto_register_llm_endpoint",
            "_auto_register_image_endpoint",
        ),
    ],
)
@pytest.mark.asyncio
async def test_serve_registers_endpoint_for_its_model_type(monkeypatch, tmp_path, cmd, registers, skips):
    from unittest.mock import AsyncMock, MagicMock

    from starlette.requests import Request

    from routes import cookbook_routes
    from routes.cookbook_helpers import ServeRequest

    monkeypatch.setattr(cookbook_routes, "TMUX_LOG_DIR", tmp_path)
    monkeypatch.setattr(cookbook_routes, "require_admin", lambda request: None)
    monkeypatch.setattr(cookbook_routes, "_binary_available", AsyncMock(return_value=True))
    monkeypatch.setattr(cookbook_routes, "load_stored_hf_token", lambda **kwargs: "")
    monkeypatch.setattr(cookbook_routes, "run_scp_async", AsyncMock(return_value=(0, b"", b"")))
    monkeypatch.setattr(cookbook_routes, "run_ssh_command_async", AsyncMock(return_value=(0, b"", b"")))
    # Returning no endpoint id keeps the crash watchdog from being scheduled.
    register = MagicMock(return_value=None)
    skip = MagicMock(return_value=None)
    monkeypatch.setattr(cookbook_routes, registers, register)
    monkeypatch.setattr(cookbook_routes, skips, skip)

    router = cookbook_routes.setup_cookbook_routes()
    serve = next(
        route.endpoint for route in router.routes
        if route.path == "/api/model/serve" and "POST" in route.methods
    )
    req = ServeRequest(repo_id="organization-a/Model-A", cmd=cmd, remote_host="gpu-box")

    response = await serve(Request({"type": "http", "headers": []}), req)

    register.assert_called_once_with(req, "gpu-box", serve_session_id=response["session_id"])
    skip.assert_not_called()


def _register_ollama(cmd: str) -> str:
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint
    from routes.cookbook_helpers import ServeRequest

    endpoint_id = _auto_register_llm_endpoint(ServeRequest(repo_id="library/model", cmd=cmd), None)
    assert endpoint_id
    return endpoint_id


@pytest.mark.parametrize("host", ["0.0.0.0", "h" * 253, "[::1]", "[2001:db8::7]"])
def test_registers_port_from_ollama_host(endpoint_db, host):
    endpoint_id = _register_ollama(f"OLLAMA_HOST={host}:11435 ollama serve")

    assert _endpoint(endpoint_db, endpoint_id).base_url == "http://localhost:11435/v1"


@pytest.mark.parametrize(
    ("cmd", "port"),
    [
        ("OLLAMA_HOST='[::1]:11435' ollama serve", 11435),
        ("OLLAMA_HOST='[::1]':11435 ollama serve", 11435),
        ("OLLAMA_HOST=localhost:11436 ollama serve", 11436),
        ("OLLAMA_HOST=[::1]:99999 ollama serve", 11434),
        ("ollama serve", 11434),
        ("EXTRA_ARGS='--port 9000' OLLAMA_HOST=[::1]:11435 ollama serve", 11435),
        ("OLLAMA_HOST=[::1]:11437 ollama serve --port=9000", 11437),
    ],
)
def test_agent_and_route_agree_on_ollama_port(endpoint_db, cmd, port):
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint
    from routes.cookbook_helpers import ServeRequest, _validate_serve_cmd
    from src.tools.cookbook import _infer_serve_port

    endpoint_id = _auto_register_llm_endpoint(
        ServeRequest(repo_id="library/model", cmd=_validate_serve_cmd(cmd)), "gpu-box",
    )
    assert _endpoint(endpoint_db, endpoint_id).base_url == f"http://gpu-box:{port}/v1"
    assert _infer_serve_port(cmd) == port


@pytest.mark.parametrize(
    ("cmd", "occupied", "expected"),
    [
        ("OLLAMA_HOST=[::1]:11435 ollama serve", 1, 11435),
        ("OLLAMA_HOST=localhost:11436 vllm serve model --port 9000", 11436, 9000),
        ("node --unhandled-rejections strict -- fixture.js --port 9200", 8080, 9200),
        ("npx -- node -- fixture.js --port 9100", 8080, 9100),
        (
            "MODEL_FILE=$(printf %s '/tmp/model.gguf') "
            '&& { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } '
            '|| { echo "No model"; exit 1; } && '
            'llama-server --model "$MODEL_FILE" --port 8001 '
            '|| python3 -m llama_cpp.server --model "$MODEL_FILE" --port 8000',
            8000, 8001,
        ),
    ],
)
def test_registration_keeps_other_serve_session(endpoint_db, cmd, occupied, expected):
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint
    from routes.cookbook_helpers import ServeRequest, _validate_serve_cmd

    previous = _launch_llm("library/previous", occupied, "serve-previous")
    current = _auto_register_llm_endpoint(
        ServeRequest(repo_id="library/current", cmd=_validate_serve_cmd(cmd)), None, "serve-current",
    )
    assert current != previous
    assert _endpoint(endpoint_db, previous).cookbook_serve_session_id == "serve-previous"
    assert _endpoint(endpoint_db, current).base_url == f"http://localhost:{expected}/v1"


@pytest.mark.parametrize(
    ("prefix", "bind", "port"),
    [
        ("", "[::1]:11435", 11435),
        ("OLLAMA_HOST=localhost ", "[::]:11435", 11435),
        ("NOTE='set OLLAMA_HOST=here' ", "[::]:11435", 11435),
        ("", "http://[::]:11436", 11436),
        ("", "[fe80::a%2]:11437", 11437),
        ("", ":11438", 11438),
        ("", "[::1]", 11434),
        ("", "[::1]:65536", 11434),
        ("OLLAMA_HOST=localhost:11435 ", "[2001:db8::7]", 11434),
        ("", "http://[::1]", 80),
        ("", "https://[::1]/v1", 443),
    ],
)
def test_remote_windows_ollama_uses_forwarded_host(endpoint_db, prefix, bind, port):
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint
    from routes.cookbook_helpers import ServeRequest, _powershell_serve_statement, _validate_serve_cmd
    from src.tools.cookbook import _infer_serve_port

    cmd = f"{prefix}OLLAMA_HOST={bind} ollama serve"
    normalized = _validate_serve_cmd(cmd, windows_paths=True)
    assert _powershell_serve_statement(normalized).endswith(f"$env:OLLAMA_HOST = '{bind}'; & 'ollama' 'serve'")
    occupied = 1 if port == 11434 else 11434
    previous = _auto_register_llm_endpoint(
        ServeRequest(repo_id="library/previous", cmd=f"llama-server --port {occupied}"), "gpu-box", "serve-previous",
    )
    req = ServeRequest(repo_id="library/current", cmd=normalized, remote_host="gpu-box", platform="windows")
    current = _auto_register_llm_endpoint(req, "gpu-box", "serve-current")
    assert current != previous
    assert _endpoint(endpoint_db, previous).cookbook_serve_session_id == "serve-previous"
    assert _endpoint(endpoint_db, current).base_url == f"http://gpu-box:{port}/v1"
    assert _infer_serve_port(cmd, powershell=True) == port


@pytest.mark.parametrize(
    ("cmd", "port"),
    [
        ("OLLAMA_HOST=http://[::]:11451 '/opt/Local Models/ollama' serve", 11451),
        ("OLLAMA_HOST=localhost OLLAMA_HOST=[::]:11452 '/opt/Local Models/ollama' serve", 11452),
        ("OLLAMA_HOST=http://llama-server:11453 ollama serve", 11453),
        ("OLLAMA_HOST=[::1] '/opt/Local Models/ollama' serve", 11434),
        ("OLLAMA_HOST=[::1]:65536 '/opt/Local Models/ollama' serve", 11434),
        ("OLLAMA_HOST=http://[::1] '/opt/Local Models/ollama' serve", 80),
        ("OLLAMA_HOST=https://[::1]:65536 '/opt/Local Models/ollama' serve", 443),
    ],
)
def test_ollama_direct_bash_keeps_existing_session(endpoint_db, cmd, port):
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint
    from routes.cookbook_helpers import ServeRequest, _validate_serve_cmd
    from src.tools.cookbook import _infer_serve_port

    occupied = 1 if port == 11434 else 11434
    previous = _auto_register_llm_endpoint(
        ServeRequest(repo_id="library/previous", cmd=f"llama-server --port {occupied}"), "gpu-box", "serve-previous",
    )
    req = ServeRequest(repo_id="library/current", cmd=_validate_serve_cmd(cmd), remote_host="gpu-box")
    current = _auto_register_llm_endpoint(req, "gpu-box", "serve-current")
    assert current != previous
    assert _endpoint(endpoint_db, previous).cookbook_serve_session_id == "serve-previous"
    assert _endpoint(endpoint_db, current).base_url == f"http://gpu-box:{port}/v1"
    assert _infer_serve_port(cmd) == port


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("[::1]:+00011435", 11435),
        ("[::1]:0", 0),
        ("http://[::1]:65535/v1", 65535),
        ("https://[::1]:65536/v1", 443),
        ("2001:db8::7", 11434),
        ("[[::1]:11435", 11434),
        ("[::1]:１２３", 11434),
        ("[::1]:" + "0" * 5000 + "11435", 11435),
        ("[::1]:" + "9" * 5000, 11434),
    ],
    ids=["zero-padded", "zero", "max", "too-large", "bare-ipv6", "nested-bracket",
         "non-ascii", "long-padding", "long-port"],
)
def test_forwarded_ollama_port(value, expected):
    from routes.cookbook_helpers import _forwarded_ollama_port

    assert _forwarded_ollama_port(value) == expected


def test_repeated_ollama_host_assignments_register_quickly(endpoint_db):
    import time

    start = time.perf_counter()
    endpoint_id = _register_ollama("OLLAMA_HOST=" * 32000 + " ollama serve")
    elapsed = time.perf_counter() - start

    # The unbounded pattern took about 30s on this input and blocked the event loop.
    assert elapsed < 4.0, f"registration took {elapsed:.2f}s"
    assert _endpoint(endpoint_db, endpoint_id).base_url == "http://localhost:11434/v1"


@pytest.mark.parametrize("reuse", [False, True])
def test_launch_keeps_endpoint_of_other_model_with_same_short_name(endpoint_db, reuse):
    if reuse:
        mirror = _launch_llm("unsloth/Llama-3.1-8B-Instruct", 8002)
    original = _launch_llm("meta-llama/Llama-3.1-8B-Instruct", 8001)

    launched = _launch_llm("unsloth/Llama-3.1-8B-Instruct", 8002)

    if reuse:
        assert launched == mirror
    assert _endpoint(endpoint_db, original) is not None
    assert _endpoint(endpoint_db, launched) is not None


@pytest.mark.parametrize("reuse", [False, True])
def test_relaunch_on_another_port_preserves_existing_endpoint(endpoint_db, reuse):
    if reuse:
        current = _launch_llm("meta-llama/Llama-3.1-8B-Instruct", 8002)
    stale = _launch_llm("Qwen/Qwen3-8B", 8001)

    launched = _launch_llm("Qwen/Qwen3-8B", 8002)

    if reuse:
        assert launched == current
    assert _endpoint(endpoint_db, stale) is not None
    assert _endpoint(endpoint_db, launched) is not None


def test_sweep_ignores_endpoint_now_serving_a_different_model(endpoint_db):
    endpoint = _launch_llm("Qwen/Qwen3-8B", 8001)
    _launch_llm("meta-llama/Llama-3.1-8B", 8001)
    _launch_llm("Qwen/Qwen3-8B", 8001)

    _launch_llm("meta-llama/Llama-3.1-8B", 8002)

    assert _endpoint(endpoint_db, endpoint) is not None


def test_sweep_ignores_endpoints_not_created_by_cookbook(endpoint_db):
    import core.database as database

    with endpoint_db() as db:
        db.add(database.ModelEndpoint(
            id="manual", name="Qwen3-8B", base_url="http://localhost:9000/v1",
            pinned_models='["Qwen/Qwen3-8B"]',
        ))
        db.commit()

    _launch_llm("Qwen/Qwen3-8B", 8002)

    assert _endpoint(endpoint_db, "manual") is not None


def test_manual_pin_order_does_not_change_on_relaunch(endpoint_db):
    import json
    from core.database import ModelEndpoint

    endpoint_id = _launch_llm("organization-a/Model-A", 8001)

    with endpoint_db() as db:
        endpoint = db.get(ModelEndpoint, endpoint_id)
        endpoint.pinned_models = json.dumps([
            "organization-a/Model-A",
            "organization-b/Model-B",
        ])
        db.commit()

    _launch_llm("organization-a/Model-A", 8001)

    with endpoint_db() as db:
        endpoint = db.get(ModelEndpoint, endpoint_id)
        assert json.loads(endpoint.pinned_models) == [
            "organization-a/Model-A",
            "organization-b/Model-B",
        ]


def test_manual_pins_cannot_trigger_endpoint_deletion(endpoint_db):
    import json
    from core.database import ModelEndpoint

    original = _launch_llm("organization-a/Model-A", 8001)

    with endpoint_db() as db:
        endpoint = db.get(ModelEndpoint, original)
        endpoint.pinned_models = json.dumps([
            "organization-a/Model-A",
            "organization-b/Model-B",
        ])
        db.commit()

    _launch_llm("organization-b/Model-B", 8002)

    assert _endpoint(endpoint_db, original) is not None


def test_unavailable_model_probe_never_deletes_another_endpoint(
    endpoint_db, monkeypatch
):
    import routes.model_routes as model_routes

    original = _launch_llm("organization-a/Model-A", 8001)

    monkeypatch.setattr(
        model_routes,
        "_probe_endpoint",
        lambda *args, **kwargs: [],
    )

    _launch_llm("organization-a/Model-A", 8002)

    assert _endpoint(endpoint_db, original) is not None


@pytest.mark.asyncio
async def test_old_watchdog_cannot_delete_reused_endpoint(
    endpoint_db,
    monkeypatch,
    endpoint_http_api,
):
    import asyncio
    import urllib.request
    import routes.cookbook_routes as cookbook_routes

    original = _launch_llm(
        "organization-a/Model-A",
        8001,
        serve_session_id="serve-old",
    )

    reused = _launch_llm(
        "organization-b/Model-B",
        8001,
        serve_session_id="serve-new",
    )

    assert original == reused

    with endpoint_db() as db:
        from core.database import ModelEndpoint

        endpoint = db.get(ModelEndpoint, reused)
        assert endpoint.cookbook_serve_session_id == "serve-new"

    router = cookbook_routes.setup_cookbook_routes()
    serve = next(
        route.endpoint
        for route in router.routes
        if route.path == "/api/model/serve"
        and "POST" in route.methods
    )

    cells = dict(
        zip(
            serve.__code__.co_freevars,
            serve.__closure__ or (),
        )
    )

    watchdog = cells["_serve_crash_watchdog"].cell_contents

    async def fake_sleep(seconds):
        return None

    def unavailable(*args, **kwargs):
        raise OSError("Server still warming up")

    monkeypatch.setattr(cookbook_routes, "task_log",
                        lambda saved, session_id: {"output": "=== Process exited with code 1 ==="})
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        unavailable,
    )

    await watchdog(
        endpoint_id=original,
        session_id="serve-old",
        remote=None,
        ssh_port=None,
        is_windows=False,
    )

    assert _endpoint(endpoint_db, reused) is not None

    # The current serve's own crash watchdog must still be able
    # to remove its endpoint when it actually fails.
    await watchdog(
        endpoint_id=reused,
        session_id="serve-new",
        remote=None,
        ssh_port=None,
        is_windows=False,
    )

    assert _endpoint(endpoint_db, reused) is None


def test_cookbook_serve_session_migration_is_idempotent(
    tmp_path,
    monkeypatch,
):
    from sqlalchemy import create_engine, inspect, text
    import core.database as database

    engine = create_engine(
        f"sqlite:///{tmp_path / 'legacy-endpoints.db'}"
    )

    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE model_endpoints "
                    "(id VARCHAR PRIMARY KEY)"
                )
            )

        monkeypatch.setattr(database, "engine", engine)

        database._migrate_add_cookbook_serve_session_id_column()
        database._migrate_add_cookbook_serve_session_id_column()

        columns = {
            column["name"]
            for column in inspect(engine).get_columns(
                "model_endpoints"
            )
        }

        assert "cookbook_serve_session_id" in columns

    finally:
        engine.dispose()


@pytest.fixture
def endpoint_http_api(endpoint_db, monkeypatch):
    """Route deletion through a disposable in-process FastAPI app."""
    import httpx
    from fastapi import FastAPI
    import routes.model_routes as model_routes
    import routes.prefs_routes as prefs_routes
    import core.constants as constants
    import src.cookbook_serve_lifecycle as lifecycle

    monkeypatch.setattr(model_routes, "SessionLocal", endpoint_db)
    monkeypatch.setattr(model_routes, "require_admin", lambda request: None)

    settings = {}
    preferences = {}
    monkeypatch.setattr(model_routes, "_load_settings", lambda: settings)
    monkeypatch.setattr(model_routes, "_save_settings", lambda value: settings.update(value))
    monkeypatch.setattr(prefs_routes, "_load", lambda: preferences)
    monkeypatch.setattr(prefs_routes, "_save", lambda value: preferences.update(value))

    # Endpoint deletion must not touch the user's running sessions.
    import src.ai_interaction as ai_interaction
    monkeypatch.setattr(ai_interaction, "get_session_manager", lambda: None)

    app = FastAPI()
    router = model_routes.setup_model_routes(None)
    app.include_router(router)

    original_client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=app)

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(constants, "internal_api_base", lambda: "http://testserver")
    monkeypatch.setattr(lifecycle, "internal_api_base", lambda: "http://testserver")

    return {"settings": settings, "preferences": preferences, "router": router}


@pytest.mark.asyncio
async def test_ownership_condition_preserves_settings_on_mismatch(
    endpoint_db, endpoint_http_api,
):
    import httpx
    original = _launch_llm("organization-a/Model-A", 8001, "serve-old")
    reused = _launch_llm("organization-b/Model-B", 8001, "serve-new")
    assert reused == original
    settings = endpoint_http_api["settings"]
    settings.update({"default_endpoint_id": reused, "default_model": "organization-b/Model-B"})
    async with httpx.AsyncClient() as client:
        response = await client.delete(
            f"http://testserver/api/model-endpoints/{reused}",
            params={"expected_cookbook_serve_session_id": "serve-old"},
        )
    assert response.status_code == 409
    assert _endpoint(endpoint_db, reused) is not None
    assert settings["default_endpoint_id"] == reused


@pytest.mark.asyncio
async def test_owned_deletion_clears_settings_and_model_cache(
    endpoint_db, endpoint_http_api,
):
    import httpx
    from core.database import Session as DbSession

    endpoint_id = _launch_llm("organization-a/Model-A", 8001, "serve-current")
    settings = endpoint_http_api["settings"]
    settings.update({
        "default_endpoint_id": endpoint_id,
        "default_model": "organization-a/Model-A",
        "foreground_model_fallbacks": [{"endpoint_id": endpoint_id, "model": "x"}],
    })
    with endpoint_db() as db:
        db.add(DbSession(
            id="owned-delete-session", name="Test", owner=None,
            endpoint_url="http://localhost:8001/v1",
            endpoint_id=endpoint_id, model="organization-a/Model-A",
            headers={"Authorization": "Bearer test-only"},
        ))
        db.commit()

    # Seed the actual model listing cache captured by the route closure.
    router = endpoint_http_api["router"]
    route = next(r for r in router.routes if r.path == "/api/model-endpoints/{ep_id}" and "DELETE" in r.methods)
    closure = dict(zip(route.endpoint.__code__.co_freevars, route.endpoint.__closure__ or ()))
    invalidate = closure["_invalidate_models_cache"].cell_contents
    cache_closure = dict(zip(invalidate.__code__.co_freevars, invalidate.__closure__ or ()))
    models_cache = cache_closure["_models_cache"].cell_contents
    models_cache["test"] = {"data": [], "time": 0}

    async with httpx.AsyncClient() as client:
        response = await client.delete(
            f"http://testserver/api/model-endpoints/{endpoint_id}",
            params={"expected_cookbook_serve_session_id": "serve-current"},
        )
    assert response.status_code == 200, response.text
    assert _endpoint(endpoint_db, endpoint_id) is None
    assert settings["default_endpoint_id"] == ""
    assert settings["foreground_model_fallbacks"] == []
    assert not models_cache
    with endpoint_db() as db:
        sess = db.get(DbSession, "owned-delete-session")
        assert sess.headers == {}


@pytest.mark.asyncio
async def test_ordinary_admin_delete_does_not_require_serve_owner(
    endpoint_db, endpoint_http_api,
):
    import httpx
    endpoint_id = _launch_llm("organization-a/Model-A", 8001, "serve-new")
    async with httpx.AsyncClient() as client:
        response = await client.delete(f"http://testserver/api/model-endpoints/{endpoint_id}")
    assert response.status_code == 200, response.text
    assert _endpoint(endpoint_db, endpoint_id) is None


def _launch_image(repo_id: str, port: int, monkeypatch) -> str:
    import src.settings as settings
    from routes.cookbook.endpoint_registration import _auto_register_image_endpoint
    from routes.cookbook_helpers import ServeRequest

    monkeypatch.setattr(settings, "load_settings", lambda: {"image_gen_enabled": True, "image_model": repo_id})
    monkeypatch.setattr(settings, "save_settings", lambda _settings: None)
    endpoint_id = _auto_register_image_endpoint(
        ServeRequest(repo_id=repo_id, cmd=f"python diffusion_server.py --model {repo_id} --port {port}"), None
    )
    assert endpoint_id
    return endpoint_id


def _rename(factory, endpoint_id: str, name: str) -> None:
    import core.database as database

    with factory() as db:
        db.get(database.ModelEndpoint, endpoint_id).name = name
        db.commit()


@pytest.mark.parametrize("relaunched", ["Qwen/Qwen3-8B", "meta-llama/Llama-3.1-8B"])
def test_relaunch_keeps_renamed_endpoint_name(endpoint_db, relaunched):
    endpoint = _launch_llm("Qwen/Qwen3-8B", 8001)
    _rename(endpoint_db, endpoint, "Workstation GPU")

    assert _launch_llm(relaunched, 8001) == endpoint

    assert _endpoint(endpoint_db, endpoint).name == "Workstation GPU"


def test_relaunch_names_endpoint_after_served_model_when_not_renamed(endpoint_db):
    endpoint = _launch_llm("Qwen/Qwen3-8B", 8001)

    for repo_id, name in [
        ("meta-llama/Llama-3.1-8B", "Llama-3.1-8B"),
        ("Qwen/Qwen3-8B", "Qwen3-8B"),
        ("meta-llama/Llama-3.1-8B", "Llama-3.1-8B"),
    ]:
        _launch_llm(repo_id, 8001)
        assert _endpoint(endpoint_db, endpoint).name == name


def test_launch_keeps_name_of_endpoint_without_pinned_models(endpoint_db):
    import core.database as database

    with endpoint_db() as db:
        db.add(database.ModelEndpoint(id="manual", name="My vLLM box", base_url="http://localhost:8001/v1"))
        db.commit()

    assert _launch_llm("Qwen/Qwen3-8B", 8001) == "manual"

    assert _endpoint(endpoint_db, "manual").name == "My vLLM box"


def test_image_relaunch_keeps_renamed_endpoint_name(endpoint_db, monkeypatch):
    endpoint = _launch_image("black-forest-labs/FLUX.1-schnell", 8100, monkeypatch)
    _rename(endpoint_db, endpoint, "Image box")

    _launch_image("stabilityai/sdxl-turbo", 8100, monkeypatch)

    assert _endpoint(endpoint_db, endpoint).name == "Image box"


def test_image_relaunch_names_endpoint_after_served_model_when_not_renamed(endpoint_db, monkeypatch):
    endpoint = _launch_image("black-forest-labs/FLUX.1-schnell", 8100, monkeypatch)

    _launch_image("stabilityai/sdxl-turbo", 8100, monkeypatch)

    assert _endpoint(endpoint_db, endpoint).name == "sdxl-turbo (image)"


@pytest.mark.parametrize("cmd, name", [
    ("llama-server --model /m/ajax.gguf --port 8000 --alias Ajax", "Ajax"),
    ("vllm serve org/Ajax-9B --port 8000 --enable-lora --lora-modules Ajax=/m/adapter", "Ajax"),
    ("python mlx_vlm_server.py --model '/m/ajax 4bit' --port 8000", "/m/ajax 4bit"),
    ("vllm serve org/Ajax-9B --served-model-name=mine --port 8000", "mine"),
    ("vllm serve org/Ajax-9B --port 8000", "org/Ajax-9B"),
])
def test_a_launched_model_is_saved_under_the_name_it_answers_to(endpoint_db, cmd, name):
    import json
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint
    from routes.cookbook_helpers import ServeRequest

    request = ServeRequest(repo_id="org/Ajax-9B", cmd=cmd)
    first = _auto_register_llm_endpoint(request, None)
    assert json.loads(_endpoint(endpoint_db, first).pinned_models) == [name]
    with endpoint_db() as db:
        import core.database as database
        db.get(database.ModelEndpoint, first).pinned_models = json.dumps(["org/Ajax-9B", "kept"])
        db.commit()
    assert _auto_register_llm_endpoint(request, None) == first
    pins = json.loads(_endpoint(endpoint_db, first).pinned_models)
    assert sorted(pins) == sorted({name, "kept"})

    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    source = _source()
    start = source.index("function _serveExpectedModel(task)")
    script = source[start:source.index("\n}\n", start) + 2] + (
        "\nconsole.log(_serveExpectedModel({ payload: { repo_id: 'org/Ajax-9B', _cmd: process.argv[1] } }));")
    shown = subprocess.run(["node", "-e", script, cmd], capture_output=True, text=True, timeout=30)
    assert shown.stdout.strip() == name, shown.stderr


def test_the_next_model_on_the_port_replaces_the_ajax_name(endpoint_db):
    from routes.cookbook.endpoint_registration import _auto_register_llm_endpoint
    from routes.cookbook_helpers import ServeRequest

    ajax = _auto_register_llm_endpoint(
        ServeRequest(repo_id="org/Ajax-9B-GGUF", cmd="llama-server --model /m/a.gguf --port 8000 --alias Ajax"), None)
    assert _endpoint(endpoint_db, ajax).name == "Ajax-9B-GGUF"
    assert _launch_llm("org/other", 8000) == ajax
    assert _endpoint(endpoint_db, ajax).name == "other"


@pytest.mark.asyncio
async def test_a_launch_that_fails_after_a_long_engine_install_leaves_no_model(endpoint_db, monkeypatch, endpoint_http_api):
    import asyncio
    import routes.cookbook_routes as cookbook_routes

    endpoint_id = _launch_llm("organization-a/Model-A", 8001, serve_session_id="serve-slow")
    serve = next(route.endpoint for route in cookbook_routes.setup_cookbook_routes().routes
                 if route.path == "/api/model/serve" and "POST" in route.methods)
    watchdog = dict(zip(serve.__code__.co_freevars, serve.__closure__))["_serve_crash_watchdog"].cell_contents
    waited = []

    async def fake_sleep(seconds):
        waited.append(seconds)

    def log(saved, session_id):
        if sum(waited) < 1200:
            return {"state": "alive", "output": "[odysseus] Installing vLLM in /engines/vllm."}
        return {"state": "alive", "output": "=== Process exited with code 1 ==="}

    monkeypatch.setattr(cookbook_routes, "task_log", log)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await watchdog(endpoint_id=endpoint_id, session_id="serve-slow", remote=None, ssh_port=None, is_windows=False)
    assert _endpoint(endpoint_db, endpoint_id) is None
