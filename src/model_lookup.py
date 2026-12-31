"""Find a model by name on the saved endpoints."""
from __future__ import annotations

import json
import re
from functools import cached_property
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.endpoint_resolver import build_chat_url, build_headers, build_models_url, resolve_endpoint_runtime
from src.image_model_ids import looks_like_image_generation_model

Route = Tuple[str, str, Dict]

_LOCAL_IMAGE_MODELS = (
    "qwen-image", "qwen/image", "z-image", "flux", "stable-diffusion",
    "sdxl", "hidream", "boogu", "krea-2", "image-edit",
)


def _id_list(value: Any) -> List[str]:
    try:
        data = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(x) for x in data if isinstance(x, (str, int, float)) and str(x)]


def _names_an_image_model(name: str) -> bool:
    lowered = (name or "").lower()
    return looks_like_image_generation_model(lowered) or any(part in lowered for part in _LOCAL_IMAGE_MODELS)


class _Endpoint:
    """One saved endpoint. It is opened and its models are listed once, when first needed."""

    def __init__(self, row: Any, owner: Optional[str], model_type: Optional[str]):
        self._row, self._owner, self._model_type = row, owner, model_type
        self._anthropic = self._list_is_a_guess = self._has_image_api = False

    def route(self, model: str) -> Route:
        return build_chat_url(self._base), model, self._headers

    @cached_property
    def models(self) -> List[str]:
        from src.llm_core import _detect_provider

        try:
            self._base, api_key = resolve_endpoint_runtime(self._row, owner=self._owner)
        except Exception:
            return []
        self._headers = build_headers(api_key, self._base)
        self._anthropic = _detect_provider(self._base) == "anthropic"
        return self._saved_anthropic_models() if self._anthropic else self._served_models()

    def _saved_anthropic_models(self) -> List[str]:
        from src.llm_core import ANTHROPIC_MODELS

        saved = _id_list(getattr(self._row, "cached_models", None)) + _id_list(getattr(self._row, "pinned_models", None))
        self._list_is_a_guess = not saved
        return list(dict.fromkeys(saved)) or list(ANTHROPIC_MODELS)

    def _served_models(self) -> List[str]:
        from src.custom_image_api import config_model_id, parse_config
        from src.llm_core import httpx_get_kimi_aware

        image_api_cfg = parse_config(getattr(self._row, "image_api", None))
        self._has_image_api = image_api_cfg is not None
        try:
            url = build_models_url(self._base)
            if url:
                response = httpx_get_kimi_aware(url, self._headers, timeout=5)
                response.raise_for_status()
                data = response.json()
                items = data if isinstance(data, list) else (data.get("data") or [])
                models = [m.get("id") for m in items if isinstance(m, dict) and m.get("id")]
                if not models:
                    models = [m.get("name") or m.get("model") for m in (data.get("models") or [])
                              if m.get("name") or m.get("model")]
            else:
                models = json.loads(self._row.cached_models or "[]")
        except Exception:
            if not image_api_cfg:
                # Saved names of an endpoint that does not answer are of no use.
                return []
            # Custom image API servers often do not implement OpenAI /models.
            models = _id_list(getattr(self._row, "cached_models", None))
        if image_api_cfg:
            api_model = config_model_id(image_api_cfg)
            if api_model:
                models.append(api_model)
            models += _id_list(getattr(self._row, "cached_models", None))
        # Manual and local image endpoints often have pinned model ids, while the
        # server lists a runtime alias or only its internal id. A gateway can keep
        # its image models in another catalogue, so pinned ids count everywhere.
        models += _id_list(getattr(self._row, "pinned_models", None))
        if self._model_type == "image":
            models += _id_list(getattr(self._row, "cached_models", None))
        return list(dict.fromkeys(models))

    def find(self, name: str) -> Optional[str]:
        wanted = name.lower()
        for model in self.models:
            if model.lower() == wanted:
                return model
        if self._anthropic:
            return self._find_claude(wanted)
        image_wanted = _names_an_image_model(name)
        for model in self.models:
            if wanted in model.lower() or model.lower() in wanted:
                if image_wanted and not _names_an_image_model(model) and not self._has_image_api:
                    continue
                return model
        # An alias that does not match must not block image generation on a local
        # endpoint: use its first model.
        if self._model_type == "image" and self.models and image_wanted:
            return self.models[0]
        return None

    def _find_claude(self, wanted: str) -> Optional[str]:
        """A shorter id is an older model here, so it never stands in for a longer one."""
        wanted = re.sub(r"-\d{8}$", "", wanted.rsplit("/", 1)[-1])
        for model in self.models:
            if wanted in model.lower():
                return model
        # Without a list from the provider, a full id may well be a newer model.
        return wanted if self._list_is_a_guess and wanted.startswith("claude-") else None


def _saved_endpoints(name_part: str, owner: Optional[str], model_type: Optional[str]) -> List[_Endpoint]:
    from src.auth_helpers import owner_filter
    from src.database import ModelEndpoint, SessionLocal

    db = SessionLocal()
    try:
        query = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)  # noqa: E712
        if model_type:
            query = query.filter(ModelEndpoint.model_type == model_type)
        if name_part:
            query = query.filter(ModelEndpoint.name.ilike(f"%{name_part}%"))
        if owner:
            query = owner_filter(query, ModelEndpoint, owner)
        rows = query.all()
        if not rows:
            raise ValueError("No enabled endpoints found" + (f" matching '{name_part}'" if name_part else ""))
        return [_Endpoint(row, owner, model_type) for row in rows]
    finally:
        db.close()


def _first_match(names: Iterable[str], endpoints: List[_Endpoint]) -> Optional[Route]:
    for name in names:
        for endpoint in endpoints:
            model = endpoint.find(name)
            if model:
                return endpoint.route(model)
    return None


def resolve_model(spec: str, owner: Optional[str] = None, model_type: Optional[str] = None) -> Route:
    """Resolve a model specifier to (endpoint_url, model_id, headers).

    Accepts:
      "model_name"               searches all configured endpoints
      "model_name@endpoint_name" looks up a specific endpoint by display name

    Raises ValueError if the model is not found.
    """
    name, _, endpoint_name = spec.rpartition("@") if "@" in spec else (spec, "", "")
    route = _first_match([name.strip()], _saved_endpoints(endpoint_name.strip(), owner, model_type))
    if route is None:
        raise ValueError(f"Model '{spec.strip()}' not found on any configured endpoint")
    return route


def resolve_first_model(names: Iterable[str], owner: Optional[str] = None) -> Route:
    """The first of *names* that an endpoint has. Each endpoint is asked for its models once.

    Raises ValueError if no endpoint has one of them.
    """
    route = _first_match(names, _saved_endpoints("", owner, None))
    if route is None:
        raise ValueError("None of these models is on a configured endpoint")
    return route


def served_model(url: str, model: str, headers: Optional[Dict], owner: Optional[str]) -> Optional[str]:
    """The name under which the endpoint serves ``model`` now, which can differ from a stored one.

    If the endpoint has no such model, this is its first one that the owner may use.
    """
    from src.llm_core import list_model_ids
    from src.model_policy import allowed_models_for_owner, is_model_allowed

    served = list_model_ids(url, headers=headers)
    if not served or model in served:
        return model
    leaf = model.rstrip("/").rsplit("/", 1)[-1]
    allowed = allowed_models_for_owner(owner)
    enforce_allowed = allowed is not None and is_model_allowed(model, allowed)
    renamed = next(
        (
            name for name in served
            if name.rstrip("/").rsplit("/", 1)[-1] == leaf
            and (not enforce_allowed or is_model_allowed(name, allowed))
        ),
        None,
    )
    return renamed or next((name for name in served if is_model_allowed(name, allowed)), None)
