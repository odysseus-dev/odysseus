"""A model is found by name on the endpoint that has it."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import src.database as database
from src import llm_core, model_lookup
from src.document_processor import _resolve_vl_model
from src.model_lookup import resolve_model

CLAUDE = "https://api.anthropic.com"
LOCAL = "http://127.0.0.1:18404/v1"


@pytest.fixture
def endpoints(monkeypatch):
    """Save endpoints and count how often a server is asked for its models."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", sessions)
    served, asked = {}, []

    def list_models(url, headers, timeout=5):
        asked.append(url)
        models = next((ids for base, ids in served.items() if url.startswith(base)), None)
        if models is None:
            raise OSError("connection refused")
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"data": [{"id": model} for model in models]})

    monkeypatch.setattr(llm_core, "httpx_get_kimi_aware", list_models)

    def add(name, base, *, serves=None, saved=None, **fields):
        if serves is not None:
            served[base] = serves
        with sessions() as db:
            db.add(database.ModelEndpoint(id=name, name=name, base_url=base,
                                          cached_models=json.dumps(saved) if saved else None, **fields))
            db.commit()

    return SimpleNamespace(add=add, asked=asked)


def model(spec, **options):
    return resolve_model(spec, **options)[1]


def test_the_chosen_claude_model_is_used(endpoints):
    endpoints.add("Claude", CLAUDE, saved=["claude-opus-5-6", "claude-opus-4-8", "claude-haiku-4-5-20251001"])

    assert model("claude-opus-4-8") == "claude-opus-4-8"
    assert model("anthropic/claude-opus-5-6") == "claude-opus-5-6"
    assert model("claude-haiku-4-5") == "claude-haiku-4-5-20251001"
    assert model("opus") == "claude-opus-5-6"
    # An older model does not stand in for a newer one.
    with pytest.raises(ValueError):
        model("claude-opus-5-6-preview")


def test_a_claude_model_works_before_the_list_was_loaded(endpoints):
    endpoints.add("Claude", CLAUDE)

    assert model("claude-sonnet-7") == "claude-sonnet-7"
    assert model("sonnet") == llm_core.ANTHROPIC_MODELS[0]
    with pytest.raises(ValueError):
        model("gpt-4o")


def test_exact_names_win_and_an_endpoint_can_be_named(endpoints):
    endpoints.add("Studio", LOCAL, serves=["qwen3:8b-large", "qwen3:8b"])
    endpoints.add("Spare", "http://127.0.0.1:18405/v1", serves=["qwen3:8b"])

    assert resolve_model("qwen3:8b")[0].startswith(LOCAL)
    assert resolve_model("qwen3:8b@Spare")[0].startswith("http://127.0.0.1:18405")
    with pytest.raises(ValueError, match="matching 'Attic'"):
        model("qwen3:8b@Attic")


def test_another_users_endpoint_is_not_used(endpoints):
    endpoints.add("Private", LOCAL, serves=["qwen3:8b"], owner="alice")

    assert model("qwen3:8b", owner="alice") == "qwen3:8b"
    with pytest.raises(ValueError):
        model("qwen3:8b", owner="bob")


def test_an_image_endpoint_serves_an_alias(endpoints):
    endpoints.add("Images", LOCAL, serves=["runtime-alias"], saved=["Qwen/Qwen-Image"], model_type="image")

    assert model("Qwen/Qwen-Image", model_type="image") == "Qwen/Qwen-Image"
    assert model("flux-2", model_type="image") == "runtime-alias"
    with pytest.raises(ValueError):
        model("unknown-text-model", model_type="image")


def test_an_installed_vision_model_is_found_with_one_request(endpoints):
    endpoints.add("Off", "http://127.0.0.1:18406/v1")
    endpoints.add("Local", LOCAL, serves=["qwen3:8b", "gemma3:4b"])

    assert _resolve_vl_model("")[1] == "gemma3:4b"
    assert len(endpoints.asked) == 2


def test_no_vision_model_is_said_plainly(endpoints):
    endpoints.add("Local", LOCAL, serves=["qwen3:8b"])
    with pytest.raises(ValueError, match="No vision model available"):
        _resolve_vl_model("")


def test_only_the_needed_account_is_opened(endpoints, monkeypatch):
    opened = []
    resolve = model_lookup.resolve_endpoint_runtime
    monkeypatch.setattr(model_lookup, "resolve_endpoint_runtime",
                        lambda row, owner=None: (opened.append(row.name), resolve(row, owner=owner))[1])
    endpoints.add("A", LOCAL, serves=["qwen3:8b"])
    endpoints.add("B", "http://127.0.0.1:18405/v1", serves=["llava"])

    model("qwen3:8b")
    assert opened == ["A"]


def test_custom_image_api_endpoint_resolves_without_models_endpoint(endpoints, monkeypatch):
    import core.database as core_db
    from src.ai_interaction import _resolve_model
    from src.custom_image_api import config_for_url

    monkeypatch.setattr(core_db, "SessionLocal", database.SessionLocal)
    image_api = json.dumps({
        "path": "/generate",
        "method": "GET",
        "response": "image",
        "model": "studio-art",
    })
    endpoints.add(
        "CustomImg",
        "http://127.0.0.1:18407",
        saved=["cached-custom-img"],
        model_type="image",
        image_api=image_api,
    )

    url, resolved_id, _headers = _resolve_model("studio-art")
    assert url.startswith("http://127.0.0.1:18407/")
    assert resolved_id == "studio-art"
    cfg = config_for_url(url)
    assert cfg is not None and cfg["path"] == "/generate" and cfg["model"] == "studio-art"
    assert model("cached-custom-img") == "cached-custom-img"


def test_custom_image_api_model_included_even_when_models_endpoint_responds(endpoints):
    image_api = json.dumps({
        "path": "/generate",
        "method": "POST",
        "response": "b64_json",
        "model": "my-custom-gen",
    })
    endpoints.add(
        "MixedImg",
        LOCAL,
        serves=["unrelated-model"],
        image_api=image_api,
    )

    assert model("my-custom-gen") == "my-custom-gen"


def test_invalid_image_api_does_not_bypass_unreachable_endpoint_check(endpoints):
    endpoints.add(
        "BrokenImg",
        "http://127.0.0.1:18408/v1",
        saved=["stale-img"],
        model_type="image",
        image_api="not valid json",
    )

    with pytest.raises(ValueError):
        model("stale-img")


def test_custom_image_api_respects_owner_scope(endpoints):
    image_api = json.dumps({"path": "/generate", "model": "private-art"})
    endpoints.add(
        "AliceImg",
        "http://127.0.0.1:18409",
        model_type="image",
        image_api=image_api,
        owner="alice",
    )

    assert model("private-art", owner="alice") == "private-art"
    with pytest.raises(ValueError):
        model("private-art", owner="bob")


def test_image_model_does_not_partially_match_chat_model(endpoints):
    endpoints.add("OpenAI", LOCAL, serves=["gpt-5.4"])

    with pytest.raises(ValueError):
        model("openai/gpt-5.4-image-2")
