"""
model_context.py

Query and cache model context window sizes from OpenAI-compatible APIs.
Provides token estimation for context usage tracking.
"""

import hashlib
import ipaddress
import json
import logging
import sys
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from urllib.parse import urlparse, urlunparse

import httpx

logger = logging.getLogger(__name__)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}
_PRIVATE_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)

# Tailscale uses the CGNAT range 100.64.0.0/10, NOT all of 100.0.0.0/8.
# A bare "100." prefix would classify public addresses (e.g. AWS ranges
# under 100.x outside the CGNAT block) as local; routes/model_routes.py
# already narrows this the same way for endpoint classification.
_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _in_tailscale_range(host: str) -> bool:
    try:
        return ipaddress.ip_address(host) in _TAILSCALE_CGNAT
    except ValueError:
        return False


def _is_private_ip_literal(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in network for network in _PRIVATE_NETWORKS)


def _is_local_host(host: str) -> bool:
    normalized = (host or "").strip().lower()
    if not normalized:
        return False
    return (
        normalized in _LOCAL_HOSTS
        or _is_private_ip_literal(normalized)
        or _in_tailscale_range(normalized)
    )


_SERVING_BASE_SUFFIXES = (
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/models",
    "/v1/responses",
    "/v1/messages",
    "/chat/completions",
    "/completions",
    "/models",
    "/responses",
    "/v1",
)

_DEFAULT_PORTS = {"http": 80, "https": 443}
_REQUEST_ONLY_HEADERS = frozenset({"content-type", "content-length", "accept", "accept-encoding"})


def _serving_base(endpoint_url: str) -> str:
    """Derive the serving root URL from a chat/base endpoint URL.

    Parses the URL and strips only known trailing endpoint suffixes so bare
    host:port URLs, bracketed IPv6 literals, and reverse-proxy path prefixes
    are preserved.
    """
    raw = (endpoint_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw.rstrip("/")
    path = (parsed.path or "").rstrip("/")
    for suffix in _SERVING_BASE_SUFFIXES:
        if path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    return urlunparse(parsed._replace(path=path, params="", query="", fragment="")).rstrip("/")


def _origin(url: str) -> Tuple[str, str, Optional[int]]:
    parsed = urlparse(url or "")
    scheme = parsed.scheme.lower()
    try:
        port = parsed.port
    except ValueError:
        return ("", "", None)
    return (scheme, (parsed.hostname or "").lower(), port or _DEFAULT_PORTS.get(scheme))


def _filter_probe_headers(headers: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    if not isinstance(headers, Mapping):
        return {}
    return {
        str(name): str(value)
        for name, value in headers.items()
        if value is not None and str(name).lower() not in _REQUEST_ONLY_HEADERS
    }


def _probe_headers_for_origins(
    trusted_origins,
    target_url: str,
    headers: Optional[Mapping[str, Any]],
) -> Dict[str, str]:
    origin = _origin(target_url)
    if not headers or not origin[1] or origin not in trusted_origins:
        return {}
    return _filter_probe_headers(headers)


def _scoped_probe_headers(
    endpoint_url: str,
    target_url: str,
    headers: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, str]]:
    filtered = _probe_headers_for_origins({_origin(endpoint_url)}, target_url, headers)
    return filtered or None


def _headers_fingerprint(headers: Optional[Mapping[str, Any]]) -> str:
    filtered = _filter_probe_headers(headers)
    if not filtered:
        return ""
    items = sorted((k.lower(), v) for k, v in filtered.items())
    material = json.dumps(items, separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _local_probe_get(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
):
    from src.endpoint_resolver import get_from_model_server
    from src.tls_overrides import llm_verify

    kwargs: Dict[str, Any] = {
        "timeout": REQUEST_TIMEOUT if timeout is None else timeout,
        "verify": llm_verify(),
        "follow_redirects": False,
    }
    if headers:
        kwargs["headers"] = headers
    return get_from_model_server(url, **kwargs)


def _normalize_base_for_compare(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/models", "/completions", "/v1/messages"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    return url


def _configured_endpoint_kinds(url: str) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(explicit_kind, effective_kind)`` for a chat/base URL when available."""
    target = _normalize_base_for_compare(url)
    if not target:
        return None, None
    if "core.database" not in sys.modules:
        return None, None
    try:
        from core.database import SessionLocal, ModelEndpoint
        db = SessionLocal()
        try:
            rows = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True).all()
            for ep in rows:
                base = _normalize_base_for_compare(getattr(ep, "base_url", "") or "")
                if not base:
                    continue
                if target != base and not target.startswith(base + "/"):
                    continue
                kind = (getattr(ep, "endpoint_kind", None) or "auto").strip().lower()
                if kind in ("local", "api", "proxy"):
                    return kind, kind
                if getattr(ep, "api_key", None):
                    parsed = urlparse(base)
                    host = (parsed.hostname or "").lower()
                    path = (parsed.path or "").rstrip("/")
                    if parsed.port != 11434 and "ollama" not in host and (path.endswith("/v1") or "/openai" in path):
                        return "auto", "proxy"
                return "auto", "auto"
        finally:
            db.close()
    except Exception:
        return None, None
    return None, None


def _configured_endpoint_kind(url: str) -> Optional[str]:
    """Return configured endpoint kind for a chat/base URL when available."""
    return _configured_endpoint_kinds(url)[1]


def _explicit_endpoint_kind(url: str) -> Optional[str]:
    """Return the explicit DB endpoint_kind before legacy proxy inference."""
    return _configured_endpoint_kinds(url)[0]


def should_probe_local_context(url: str) -> bool:
    """Whether to probe local runtime context endpoints (/slots, /props, LM Studio).

    Explicit ``api`` / ``proxy`` overrides stay authoritative. Auto-configured
    endpoints on local, RFC1918, IPv6 ULA, or Tailscale hosts are probed even
    when an API key is configured, without changing ``is_local_endpoint`` for
    request-body hints or the local model gate.
    """
    explicit_kind = _explicit_endpoint_kind(url)
    if explicit_kind == "local":
        return True
    if explicit_kind in ("api", "proxy"):
        return False
    if explicit_kind is None:
        configured_kind = _configured_endpoint_kind(url)
        if configured_kind == "local":
            return True
        if configured_kind in ("api", "proxy"):
            return False
    try:
        host = urlparse(url).hostname or ""
        return _is_local_host(host)
    except Exception:
        return False


def is_local_endpoint(url: str) -> bool:
    """Check if URL points to a local/private/tailscale address."""
    kind = _configured_endpoint_kind(url)
    if kind in ("api", "proxy"):
        return False
    if kind == "local":
        return True
    try:
        host = urlparse(url).hostname or ""
        return _is_local_host(host)
    except Exception:
        return False

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_CONTEXT = 128000
REQUEST_TIMEOUT = 5

# Known context windows for major API models (used as fallback when /models
# endpoint doesn't report context_length).
# Substring matching — use the shortest unique prefix so variants get caught.
KNOWN_CONTEXT_WINDOWS = {
    # --- Anthropic ---
    'claude-fable-5-2': 1000000,
    'claude-fable-5': 1000000,
    'claude-mythos-5-2': 1000000,
    'claude-mythos-5': 1000000,
    'claude-opus-5-6': 1000000,
    'claude-opus-5-5': 1000000,
    'claude-opus-5': 1000000,
    'claude-opus-4-8': 1000000,
    'claude-opus-4-7': 1000000,
    'claude-opus-4-6': 1000000,
    'claude-opus-4-5': 200000,
    'claude-opus-4': 200000,
    'claude-sonnet-5': 1000000,
    'claude-sonnet-4-6': 1000000,
    'claude-sonnet-4': 200000,
    'claude-haiku-5-5': 1000000,
    'claude-haiku-4': 200000,
    'claude-haiku-3-5': 200000,
    'claude-3-5-sonnet': 200000,
    'claude-3-5-haiku': 200000,
    'claude-3-opus': 200000,
    'claude-3-sonnet': 200000,
    'claude-3-haiku': 200000,

    # --- OpenAI ---
    'gpt-6-astra': 1050000,
    'gpt-6.2-astra': 1050000,
    'gpt-6.3-astra': 1050000,
    'gpt-6-sol': 1050000,
    'gpt-6.1-sol': 1050000,
    'gpt-6.2-sol': 1050000,
    'gpt-6.1-terra': 1050000,
    'gpt-6-luna': 1050000,
    'gpt-5.6-sol': 1050000,
    'gpt-5.6-terra': 1050000,
    'gpt-5.6-luna': 1050000,
    'gpt-5.5': 1050000,
    'gpt-5.4': 1050000,
    'gpt-5.4-mini': 400000,
    'gpt-5.4-nano': 400000,
    'gpt-5.2': 400000,
    'gpt-5': 400000,
    'gpt-5-mini': 400000,
    'gpt-5-nano': 400000,
    'gpt-4.1': 1047576,
    'gpt-4.1-mini': 1047576,
    'gpt-4.1-nano': 1047576,
    'gpt-4o': 128000,
    'gpt-4o-mini': 128000,
    'gpt-4-turbo': 128000,
    'gpt-4': 8192,
    'gpt-3.5-turbo': 16385,
    'o1': 200000,
    'o1-mini': 128000,
    'o1-pro': 200000,
    'o3': 200000,
    'o3-mini': 200000,
    'o4-mini': 200000,

    # --- DeepSeek ---
    'deepseek-chat': 64000,
    'deepseek-coder': 64000,
    'deepseek-reasoner': 64000,
    'deepseek-r1': 64000,
    'deepseek-v3': 64000,
    'deepseek-v2': 64000,
    'deepseek-v4': 64000,
    # Provider aliases used by configured Odysseus endpoints may omit the
    # generation name. Keep them out of the unknown/small-model fallback,
    # which otherwise trims multi-turn tool history to ~1K tokens.
    'deepseek-flash': 64000,

    # --- Google ---
    'gemini-2.5-pro': 1048576,
    'gemini-2.5-flash': 1048576,
    'gemini-2.0-flash': 1048576,
    'gemini-1.5-pro': 1048576,
    'gemini-1.5-flash': 1048576,
    'gemma-4': 262144,
    'gemma-3': 128000,
    'gemma-2': 8192,

    # --- Mistral ---
    'mistral-large': 128000,
    'mistral-medium': 32000,
    'mistral-small': 32000,
    'mistral-nemo': 128000,
    'mistral-7b': 32000,
    'mixtral': 32000,
    'codestral': 32000,
    'pixtral': 128000,

    # --- xAI ---
    'grok-4': 131072,
    'grok-3': 131072,
    'grok-2': 131072,

    # --- Meta / Llama ---
    'llama-4': 1048576,
    'llama-3.3': 131072,
    'llama-3.2': 131072,
    'llama-3.1': 131072,
    'llama-3': 131072,

    # --- Qwen ---
    'qwen3': 131072,
    'qwen2.5': 131072,
    'qwen2': 32768,
    'qwq': 32768,

    # --- Cohere ---
    'command-r-plus': 128000,
    'command-r': 128000,
    'command-a': 256000,

    # --- Perplexity ---
    'sonar-pro': 200000,
    'sonar': 128000,

    # --- MiniMax ---
    'minimax': 1000000,

    # --- Moonshot / Kimi ---
    'moonshot': 128000,
    'kimi': 128000,

    # --- Microsoft ---
    'phi-4': 16000,
    'phi-3': 128000,

    # --- Nvidia ---
    'nemotron': 131072,

    # --- Yi ---
    'yi-large': 32768,
    'yi-1.5': 16384,

    # --- 01.ai ---
    'yi-lightning': 16384,

    # --- Nous ---
    'hermes': 131072,
    'nous-hermes': 131072,

    # --- Xiaomi ---
    'mimo-v2.5-pro': 1048576,
    'mimo-v2.5': 1048576,

    # --- Open community ---
    'dolphin': 32768,
    'mythomax': 4096,
    'wizard': 32768,
    'openchat': 8192,
    'solar': 32768,
}

# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------
_context_cache: Dict[Tuple[str, ...], Tuple[int, bool]] = {}
# A local server can restart with another window under the same model name, and a
# server that did not answer may answer later. Those results are kept only long
# enough to serve the lookups of one chat turn.
_RECENT_CONTEXT_SECONDS = 5.0
_recent_context_cache: Dict[Tuple[str, ...], Tuple[float, Tuple[int, bool]]] = {}


def _get_context_length_cached(
    endpoint_url: str,
    model: str,
    headers: Optional[Mapping[str, Any]] = None,
) -> Tuple[int, bool]:
    """Return (context_length, known). ``known`` is False only when the value is a
    bare DEFAULT_CONTEXT fallback (no endpoint report and not in the known table)."""
    configured_kind = _configured_endpoint_kind(endpoint_url)
    probe_local = should_probe_local_context(endpoint_url)
    # Key on (endpoint_url, model): the same model id can be served by two
    # different remote endpoints with different real context windows (e.g. a
    # capped proxy vs. the full provider), so caching by model id alone would
    # serve one endpoint's window for the other (issue #2603).
    auth_fp = _headers_fingerprint(headers)
    cache_key: Tuple[str, ...] = (endpoint_url, model, auth_fp) if auth_fp else (endpoint_url, model)
    if not probe_local and cache_key in _context_cache:
        return _context_cache[cache_key]
    recent = _recent_context_cache.get(cache_key)
    if recent and time.monotonic() - recent[0] < _RECENT_CONTEXT_SECONDS:
        return recent[1]

    if headers:
        ctx, known = _query_context_length(endpoint_url, model, headers=headers)
    else:
        ctx, known = _query_context_length(endpoint_url, model)
    if not probe_local and (ctx != DEFAULT_CONTEXT or configured_kind in ("api", "proxy")):
        _context_cache[cache_key] = (ctx, known)
    else:
        if len(_recent_context_cache) > 256:
            _recent_context_cache.clear()
        _recent_context_cache[cache_key] = (time.monotonic(), (ctx, known))
    logger.info(f"Context length for {model}: {ctx}")
    return ctx, known


def _configured_context_window(endpoint_url: str, model: str) -> Optional[int]:
    """Admin-set Ollama ``num_ctx`` for this model, if any (Settings → Added Models).

    Checked outside the discovery cache so a saved value applies on the next call.
    Imported lazily: this module sits below ``src.model_customization``.
    """
    from src.model_customization import context_window_override
    return context_window_override(endpoint_url, model)


def get_context_length(
    endpoint_url: str,
    model: str,
    headers: Optional[Mapping[str, Any]] = None,
) -> int:
    """Get the context window size for a model.

    Queries /v1/models on the endpoint and looks for context_length
    or context_window fields. Caches result per (endpoint, model).
    Falls back to DEFAULT_CONTEXT if unavailable.

    This waits for the network. Async code has to call it through
    ``asyncio.to_thread``, or a model server that does not answer stops every
    other request.
    """
    override = _configured_context_window(endpoint_url, model)
    if override:
        return override
    if headers:
        return _get_context_length_cached(endpoint_url, model, headers=headers)[0]
    return _get_context_length_cached(endpoint_url, model)[0]


def get_context_length_known(
    endpoint_url: str,
    model: str,
    headers: Optional[Mapping[str, Any]] = None,
) -> Tuple[int, bool]:
    """Like ``get_context_length`` but also returns whether the window was actually
    discovered (endpoint-reported or in the known-models table) rather than the bare
    DEFAULT_CONTEXT fallback. Callers that *scale* a budget off the window must not
    trust an unknown value — a fallback 128K isn't proof the model holds 128K
    (review on #4122)."""
    override = _configured_context_window(endpoint_url, model)
    if override:
        return override, True
    if headers:
        return _get_context_length_cached(endpoint_url, model, headers=headers)
    return _get_context_length_cached(endpoint_url, model)


def budget_context_for_model(
    endpoint_url: str,
    model: str,
    *,
    fallback: int = 0,
    headers: Optional[Mapping[str, Any]] = None,
) -> int:
    """Context window to scale the agent input budget against.

    Returns the *freshly discovered* window when it was actually proven
    (endpoint-reported / known table), else 0 so auto-scaling stays conservative.
    Crucially this binds the ``known`` flag to the value it proves — callers must
    not pair this flag with a context length from a *different* lookup (a stale
    local re-query, or a caller that didn't pass one), which would budget off an
    unproven number (review on #4122). On probe error, returns ``fallback`` (the
    caller's best-known value) to preserve prior behaviour."""
    try:
        if headers:
            ctx, known = get_context_length_known(endpoint_url, model, headers=headers)
        else:
            ctx, known = get_context_length_known(endpoint_url, model)
        return ctx if known else 0
    except Exception:
        return fallback


def _lookup_known(model: str) -> Optional[int]:
    """The known context window whose name is the longest one found in ``model``."""
    from src.model_pricing import match_model_key
    return KNOWN_CONTEXT_WINDOWS.get(match_model_key(model, KNOWN_CONTEXT_WINDOWS))


def _model_ctx_from_entry(m: dict) -> Optional[int]:
    """Extract a positive context window from one /models catalog entry.

    Checks the common top-level fields first, then a nested meta/model_extra
    object. Returns None when no positive window is reported.
    """
    if not isinstance(m, dict):
        return None
    for field in (
        "context_length",
        "context_window",
        "max_model_len",
        "max_context_length",
        "max_seq_len",
    ):
        val = m.get(field)
        if val and isinstance(val, (int, float)) and val > 0:
            return int(val)
    meta = m.get("meta") or m.get("model_extra") or {}
    if isinstance(meta, dict):
        # n_ctx is the actual serving context (set via -c flag in llama.cpp)
        for field in ("n_ctx", "context_length", "context_window", "max_model_len"):
            val = meta.get(field)
            if val and isinstance(val, (int, float)) and val > 0:
                return int(val)
    return None


# Per-endpoint cache of the {model_id: context_length} map parsed from a
# proxy/api catalog. api/proxy endpoints skip the /models download on every
# lookup because a large catalog is expensive; caching the whole map lets us
# pay that download at most once per endpoint instead of once per model.
_catalog_ctx_cache: Dict[str, Dict[str, int]] = {}


def _proxy_catalog_context(endpoint_url: str, model: str) -> Optional[int]:
    """Context window for a model read from the endpoint's /models catalog.

    Fetches the catalog once per endpoint and caches the full id->context map,
    so an api/proxy endpoint serving a model that isn't in KNOWN_CONTEXT_WINDOWS
    (e.g. a new OpenRouter model) still reports its real window instead of the
    bare default. Returns None when the catalog can't be read or doesn't list a
    positive window for the model.
    """
    cat = _catalog_ctx_cache.get(endpoint_url)
    if cat is None:
        from src.endpoint_resolver import build_models_url
        try:
            r = httpx.get(build_models_url(endpoint_url), timeout=REQUEST_TIMEOUT)
        except Exception as e:
            logger.debug(f"Failed to fetch proxy catalog for context length: {e}")
            return None
        if not r.is_success:
            return None
        cat = {}
        try:
            for m in (r.json().get("data") or []):
                mid = m.get("id") if isinstance(m, dict) else None
                ctx = _model_ctx_from_entry(m) if mid else None
                if mid and ctx:
                    cat[mid] = ctx
        except Exception as e:
            logger.debug(f"Failed to parse proxy catalog for context length: {e}")
            return None
        _catalog_ctx_cache[endpoint_url] = cat

    if model in cat:
        return cat[model]
    # Catalog ids may carry a provider prefix (e.g. "openai/gpt-4o") while the
    # session stores the bare id; match on the trailing segment as a fallback.
    base = model.split("/")[-1]
    for mid, ctx in cat.items():
        if mid.split("/")[-1] == base:
            return ctx
    return None


def _query_context_length(
    endpoint_url: str,
    model: str,
    headers: Optional[Mapping[str, Any]] = None,
) -> Tuple[int, bool]:
    """Query the model API for context length. Returns (context_length, known) where
    ``known`` is False only for the bare DEFAULT_CONTEXT fallback."""
    known = _lookup_known(model)
    api_ctx = None
    configured_kind = _configured_endpoint_kind(endpoint_url)
    probe_local = should_probe_local_context(endpoint_url)

    # Large OpenAI-compatible proxies can make /models expensive. If the
    # endpoint is configured as API/proxy (and not a local runtime eligible
    # for loaded-context probing), prefer known context metadata (or the
    # default) over downloading the full catalog.
    if configured_kind in ("api", "proxy") and not probe_local:
        if known:
            logger.info(f"Using known context window for {model}: {known}")
            return known, True
        # Not in the known table: read the real window from the catalog (cached
        # once per endpoint) instead of capping every unknown model at the
        # default — that under-reported large windows on aggregators like
        # OpenRouter (issue #4886).
        api_ctx = _proxy_catalog_context(endpoint_url, model)
        if api_ctx:
            logger.info(f"Proxy catalog reports context window for {model}: {api_ctx}")
            return api_ctx, True
        return DEFAULT_CONTEXT, False

    # Try local serving-runtime endpoints first — they report the actual loaded
    # context window rather than an architectural maximum.
    if probe_local:
        base = _serving_base(endpoint_url)
        if base:
            try:
                slots_url = f"{base}/slots"
                r = _local_probe_get(
                    slots_url,
                    headers=_scoped_probe_headers(endpoint_url, slots_url, headers),
                    timeout=REQUEST_TIMEOUT,
                )
                if r.is_success:
                    slots = r.json()
                    if isinstance(slots, list) and slots and isinstance(slots[0], dict):
                        n_ctx = slots[0].get("n_ctx")
                        if not isinstance(n_ctx, bool) and isinstance(n_ctx, int) and n_ctx > 0:
                            logger.info(f"llama.cpp /slots reports n_ctx={n_ctx} for {model}")
                            return n_ctx, True
            except (httpx.TimeoutException, httpx.ConnectError) as e:
                # The first probe failed to reach the server; the other paths
                # sit on the same server, so do not block waiting on them.
                logger.info(f"No answer from {base} about the context window of {model}: {type(e).__name__}")
                return (known, True) if known else (DEFAULT_CONTEXT, False)
            except Exception:
                pass

            # llama-server only exposes /slots when started with --slots. Its
            # /props endpoint still reports the active serving context, and is
            # the authoritative value for single-slot servers. Once /slots
            # reached the server, a /props or LM Studio probe failure must
            # still fall through to /v1/models rather than discarding it.
            skip_lmstudio = False
            try:
                props_url = f"{base}/props"
                r = _local_probe_get(
                    props_url,
                    headers=_scoped_probe_headers(endpoint_url, props_url, headers),
                    timeout=REQUEST_TIMEOUT,
                )
                if r.is_success:
                    props = r.json()
                    generation = props.get("default_generation_settings") if isinstance(props, dict) else None
                    n_ctx = generation.get("n_ctx") if isinstance(generation, dict) else None
                    if not isinstance(n_ctx, bool) and isinstance(n_ctx, (int, float)) and n_ctx > 0:
                        logger.info(f"llama.cpp /props reports n_ctx={int(n_ctx)} for {model}")
                        return int(n_ctx), True
            except (httpx.TimeoutException, httpx.ConnectError):
                skip_lmstudio = True
            except Exception:
                pass

            if not skip_lmstudio:
                from src.model_capability_readers.lmstudio import (
                    extract_lmstudio_v0_loaded_context,
                    extract_lmstudio_v1_loaded_context,
                )

                confirmed_unloaded = False
                skip_v0 = False
                try:
                    v1_url = f"{base}/api/v1/models"
                    r = _local_probe_get(
                        v1_url,
                        headers=_scoped_probe_headers(endpoint_url, v1_url, headers),
                        timeout=REQUEST_TIMEOUT,
                    )
                    if r.is_success:
                        ctx, confirmed_unloaded = extract_lmstudio_v1_loaded_context(r.json(), model)
                        if ctx:
                            logger.info(f"LM Studio /api/v1/models reports loaded_context_length={ctx} for {model}")
                            return ctx, True
                except (httpx.TimeoutException, httpx.ConnectError):
                    skip_v0 = True
                except Exception:
                    pass

                if not confirmed_unloaded and not skip_v0:
                    try:
                        v0_url = f"{base}/api/v0/models"
                        r = _local_probe_get(
                            v0_url,
                            headers=_scoped_probe_headers(endpoint_url, v0_url, headers),
                            timeout=REQUEST_TIMEOUT,
                        )
                        if r.is_success:
                            ctx = extract_lmstudio_v0_loaded_context(r.json(), model)
                            if ctx:
                                logger.info(f"LM Studio /api/v0/models reports loaded_context_length={ctx} for {model}")
                                return ctx, True
                    except Exception:
                        pass

    # GitHub Copilot's /models requires auth + X-GitHub-Api-Version headers that
    # aren't available here; an unauthenticated probe just 400s. All Copilot
    # picker models are major API models covered by the known-context table, so
    # rely on that instead of a doomed network call.
    from src.copilot import is_copilot_base
    if is_copilot_base(endpoint_url):
        if known:
            logger.info(f"Using known context window for {model}: {known}")
            return known, True
        return DEFAULT_CONTEXT, False

    from src.endpoint_resolver import build_models_url

    models_url = build_models_url(endpoint_url)
    if models_url:
        try:
            models_headers = _scoped_probe_headers(endpoint_url, models_url, headers)
            r = _local_probe_get(models_url, headers=models_headers, timeout=REQUEST_TIMEOUT)
            if r.is_success:
                data = r.json()
                models_list = data.get("data") or []

                for m in models_list:
                    mid = m.get("id", "")
                    if mid == model or mid.split("/")[-1] == model.split("/")[-1]:
                        api_ctx = _model_ctx_from_entry(m)
                        break
        except Exception as e:
            logger.debug(f"Failed to query context length for {model}: {e}")

    # For local/self-hosted endpoints, trust the API value (user set --max-model-len)
    # For cloud APIs, use the larger value (API can report low defaults)
    if api_ctx and known:
        if probe_local and api_ctx < known:
            logger.info(f"Local endpoint reports {api_ctx} for {model} (known max: {known}) — using API value")
            return api_ctx, True
        result = max(api_ctx, known)
        if api_ctx < known:
            logger.info(f"API reported {api_ctx} for {model}, using known {known} instead")
        return result, True
    if api_ctx:
        return api_ctx, True
    if known:
        logger.info(f"Using known context window for {model}: {known}")
        return known, True

    return DEFAULT_CONTEXT, False


def estimate_text_tokens(value: object) -> int:
    """Estimate tokens for one text value without undercounting Unicode."""

    text = value if isinstance(value, str) else str(value or "")
    dense = 0
    for char in text:
        if ord(char) > 127:
            dense += 1
    return dense + int((len(text) - dense) * 0.3)


# Private alias retained for callers/tests that imported the helper while it was
# internal. New code should use the public name so every context-shaping path
# shares the same Unicode-aware estimate.
_estimate_text_tokens = estimate_text_tokens


def estimate_tokens(messages: List[Dict]) -> int:
    """Rough token estimate for a list of messages.

    Uses chars * 0.3 for Latin-heavy text and approximately one token per CJK
    character. A single global character ratio severely undercounts CJK input
    and can prevent context compaction from running before provider rejection.
    Also adds ~4 tokens per message for role/formatting overhead, and counts
    assistant tool_calls (name + arguments) — a tool-only turn carries
    content=None with the real payload in tool_calls, so ignoring them made the
    estimate (and the compaction/trim gates that rely on it) blind to large
    tool arguments.
    """
    total = 0
    for msg in messages:
        total += 4  # per-message overhead (role, separators)
        # Some adapters require reasoning on prior assistant tool calls.
        # Budget what the request actually retains, without exposing it.
        reasoning = msg.get("reasoning_content")
        if isinstance(reasoning, str):
            total += estimate_text_tokens(reasoning)
        content = msg.get("content", "")
        if isinstance(content, str):
            total += estimate_text_tokens(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    total += estimate_text_tokens(item.get("text", ""))
        # Tool calls carry real payload too: a tool-only assistant turn is stored
        # with content=None and the actual args (e.g. a create_document body) in
        # tool_calls[].function.arguments. Ignoring them made large tool arguments
        # read as ~0 tokens, so the compaction/trim gates missed genuine overflow.
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                name = fn.get("name", "") or ""
                args = fn.get("arguments", "") or ""
                if not isinstance(args, str):
                    args = str(args)  # some shapes store arguments as a dict
                total += 4  # per tool-call overhead (id, type, wrapper)
                total += estimate_text_tokens(str(name) + args)
    return total
