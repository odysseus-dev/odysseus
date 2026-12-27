"""Narrow synchronous Chroma v2 HTTP client built on httpx and stdlib json.

Implements only the Chroma REST API v2 operations Odysseus uses for RAG,
memory vectors, tool retrieval, and legacy migration. Avoids the upstream
``chromadb-client`` package and its transitive ``orjson`` dependency.
"""

from __future__ import annotations

import base64
import ipaddress
import itertools
import json
import math
import os
import re
import reprlib
import struct
import threading
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import httpx
import numpy as np

DEFAULT_TENANT = "default_tenant"
DEFAULT_DATABASE = "default_database"
DEFAULT_KEEPALIVE_SECS = 40.0
DEFAULT_REQUEST_TIMEOUT = 60.0

_API_V2_PREFIX = "/api/v2"
_DEFAULT_GET_INCLUDE = ("metadatas", "documents")
_DEFAULT_QUERY_INCLUDE = ("metadatas", "documents", "distances")
_NOT_FOUND_ERROR_NAMES = frozenset({"NotFoundError", "InvalidCollectionException"})
_AUTH_HEADER_RE = re.compile(r"(?i)(\bauthorization\s*[:=]\s*(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+")
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{6,}")
_BASIC_B64_RE = re.compile(
    r"\b([Bb][Aa][Ss][Ii][Cc])\s+"
    r"(?:(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)"
    r"|(?=[A-Za-z0-9+/][A-Za-z0-9+/]*[A-Z0-9+/])"
    r"(?=(?:[A-Za-z0-9+/]{4})+(?:\s|$|[,;)\"'\]}]))[A-Za-z0-9+/]{4,})"
    r"(?=\s|$|[,;)\"'\]}])"
)
_SECRET_HEADER_TOKENS = ("auth", "token", "secret", "key", "pass", "cred")
_BOUNDED_REPR = reprlib.Repr()
_BOUNDED_REPR.maxlevel = 2
_BOUNDED_REPR.maxdict = 4
_BOUNDED_REPR.maxlist = 4
_BOUNDED_REPR.maxtuple = 4
_BOUNDED_REPR.maxset = 4
_BOUNDED_REPR.maxstring = 160
_BOUNDED_REPR.maxother = 120


def _strip_query_and_fragment(text: str) -> str:
    for sep in ("?", "#"):
        if sep in text:
            text = text.split(sep, 1)[0]
    return text


def _redact_url_for_error(raw: str) -> str:
    """Strip embedded credentials before query/fragment stripping, keeping '@' in path visible."""
    text = str(raw or "")
    scheme_prefix = ""
    rest = text
    if "://" in text:
        scheme, rest = text.split("://", 1)
        scheme_prefix = f"{scheme}://"

    if "/" in rest:
        before_slash, after_slash = rest.split("/", 1)
        suffix = "/" + after_slash
    else:
        before_slash, suffix = rest, ""

    if "@" in before_slash:
        _, host_part = before_slash.rsplit("@", 1)
        if "?" in host_part or "#" in host_part:
            return f"{scheme_prefix}***@{_strip_query_and_fragment(host_part)}"
        return f"{scheme_prefix}***@{host_part}{_strip_query_and_fragment(suffix)}"

    if ("?" in before_slash or "#" in before_slash) and "@" in rest:
        _, host_and_path = rest.rsplit("@", 1)
        return f"{scheme_prefix}***@{_strip_query_and_fragment(host_and_path)}"

    if "?" in before_slash or "#" in before_slash:
        return f"{scheme_prefix}{_strip_query_and_fragment(before_slash)}"

    if (
        ":" in before_slash
        and "@" in suffix
        and not (before_slash.startswith("[") and before_slash.endswith("]"))
        and not before_slash.rsplit(":", 1)[1].isdigit()
    ):
        _, host_and_path = rest.rsplit("@", 1)
        return f"{scheme_prefix}***@{_strip_query_and_fragment(host_and_path)}"

    return f"{scheme_prefix}{before_slash}{_strip_query_and_fragment(suffix)}"


def _expand_secret_forms(secrets: Sequence[str]) -> Tuple[str, ...]:
    """Include repr-escaped and JSON-escaped variants of configured secrets (min length 3)."""
    forms: List[str] = []
    for secret in secrets:
        if not secret:
            continue
        forms.append(secret)
        if len(secret) >= 3:
            for variant in (
                repr(secret)[1:-1],
                secret.replace("\\", "\\\\").replace("'", "\\'"),
                secret.replace("\\", "\\\\").replace('"', '\\"'),
                json.dumps(secret)[1:-1],
            ):
                if len(variant) >= 3:
                    forms.append(variant)
    return tuple(sorted(set(forms), key=len, reverse=True))


def _scrub_error_detail(
    text: str,
    *,
    secrets: Sequence[str] = (),
    max_len: int = 512,
) -> str:
    """Scrub configured credentials and auth tokens, then bound error detail length."""
    cleaned = str(text)
    for secret in _expand_secret_forms(secrets):
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _BEARER_TOKEN_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _BASIC_B64_RE.sub(r"\1 [REDACTED]", cleaned)
    if len(cleaned) > max_len:
        return cleaned[:max_len] + "...(truncated)"
    return cleaned


def _summarize_payload(value: Any, *, secrets: Sequence[str] = (), depth: int = 0) -> str:
    """Build a bounded representation of a malformed payload without full repr() on huge containers."""
    if isinstance(value, str):
        max_secret = max((len(s) for s in secrets), default=0)
        window = max(1024, max_secret + 256)
        sample = value[:window] + ("...(truncated)" if len(value) > window else "")
        scrubbed = _scrub_error_detail(sample, secrets=secrets, max_len=160)
        return repr(scrubbed)
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    if isinstance(value, list):
        if depth >= 2:
            return f"[... ({len(value)} items)]"
        items = [_summarize_payload(item, secrets=secrets, depth=depth + 1) for item in value[:4]]
        if len(value) > 4:
            items.append(f"... ({len(value)} items)")
        return "[" + ", ".join(items) + "]"
    if isinstance(value, tuple):
        if depth >= 2:
            return f"(... ({len(value)} items))"
        items = [_summarize_payload(item, secrets=secrets, depth=depth + 1) for item in value[:4]]
        if len(value) > 4:
            items.append(f"... ({len(value)} items)")
        return "(" + ", ".join(items) + ("," if len(items) == 1 and len(value) == 1 else "") + ")"
    if isinstance(value, dict):
        if depth >= 2:
            return f"{{... ({len(value)} keys)}}"
        pairs = [
            f"{_summarize_payload(k, secrets=secrets, depth=depth + 1)}: "
            f"{_summarize_payload(v, secrets=secrets, depth=depth + 1)}"
            for k, v in itertools.islice(value.items(), 4)
        ]
        if len(value) > 4:
            pairs.append(f"... ({len(value)} keys)")
        return "{" + ", ".join(pairs) + "}"
    return _scrub_error_detail(_BOUNDED_REPR.repr(value), secrets=secrets, max_len=160)


def _format_malformed_payload(
    context: str,
    payload: Any,
    *,
    secrets: Sequence[str] = (),
    max_len: int = 256,
) -> str:
    """Format a 2xx shape-guard error with payload type and scrubbed, bounded summary."""
    summary = _scrub_error_detail(
        _summarize_payload(payload, secrets=secrets),
        secrets=secrets,
        max_len=max_len,
    )
    return f"{context} (type={type(payload).__name__}): {summary}"


def _collect_configured_secrets(
    auth_headers: Mapping[str, str],
    extra_headers: Optional[Mapping[str, str]],
) -> Tuple[str, ...]:
    """Collect configured credential values (raw, Basic user/pass parts, and encoded) for scrubbing."""
    candidates: List[str] = []

    def _add_basic_parts(raw_creds: str) -> None:
        if ":" not in raw_creds:
            return
        user, password = raw_creds.split(":", 1)
        for part in (user.strip(), password.strip()):
            if len(part) >= 3:
                candidates.append(part)

    def _add_value(val: Any) -> None:
        if not isinstance(val, str):
            return
        stripped = val.strip()
        if len(stripped) >= 3:
            candidates.append(stripped)
        lowered = stripped.lower()
        for prefix in ("bearer ", "basic "):
            if lowered.startswith(prefix):
                token = stripped[len(prefix) :].strip()
                if len(token) >= 3:
                    candidates.append(token)
                if prefix == "basic " and token:
                    try:
                        decoded = base64.b64decode(token.encode("ascii"), validate=True).decode("utf-8")
                    except (ValueError, UnicodeDecodeError):
                        decoded = ""
                    if decoded:
                        if len(decoded.strip()) >= 3:
                            candidates.append(decoded.strip())
                        _add_basic_parts(decoded)

    provider = (os.getenv("CHROMA_CLIENT_AUTH_PROVIDER") or "").strip()
    if provider:
        env_creds = os.getenv("CHROMA_CLIENT_AUTH_CREDENTIALS")
        _add_value(env_creds)
        lowered_provider = provider.lower()
        if isinstance(env_creds, str) and (
            lowered_provider in ("basic", "chromadb.auth.basic_authn.basicauthclientprovider")
            or lowered_provider.endswith(".basicauthclientprovider")
        ):
            _add_basic_parts(env_creds)
    for v in auth_headers.values():
        _add_value(v)
    if extra_headers:
        for k, v in extra_headers.items():
            kl = str(k).lower()
            if any(tok in kl for tok in _SECRET_HEADER_TOKENS):
                _add_value(v)

    unique = sorted(set(candidates), key=len, reverse=True)
    return tuple(unique)


class ChromaClientError(RuntimeError):
    """Error raised when a Chroma v2 HTTP request fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        error_type: Optional[str] = None,
        trace_id: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.trace_id = trace_id


class ChromaNotFoundError(ChromaClientError):
    """Raised when a requested Chroma collection or resource does not exist."""


class ChromaVersionError(ChromaClientError):
    """Raised when the target server does not expose the Chroma v2 HTTP API."""


class _ClientClosedError(ChromaClientError):
    """Internal pre-send error raised only when a client is already closing or closed."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=None, error_type="ClientClosedError")


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean value for {name}: {raw!r}")


def _resolve_ssl_verify_from_env() -> Optional[Union[bool, str]]:
    raw = os.getenv("CHROMA_SERVER_SSL_VERIFY")
    if raw is None or not raw.strip():
        return None
    val = raw.strip()
    lowered = val.lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    return val


def _resolve_auth_headers_from_env() -> Dict[str, str]:
    provider = (os.getenv("CHROMA_CLIENT_AUTH_PROVIDER") or "").strip()
    if not provider:
        return {}
    credentials = os.getenv("CHROMA_CLIENT_AUTH_CREDENTIALS")
    if not credentials:
        raise ValueError(
            "CHROMA_CLIENT_AUTH_PROVIDER is configured but CHROMA_CLIENT_AUTH_CREDENTIALS is empty"
        )
    lowered = provider.lower()
    if lowered in ("token", "chromadb.auth.token_authn.tokenauthclientprovider") or lowered.endswith(
        ".tokenauthclientprovider"
    ):
        header_name = (os.getenv("CHROMA_AUTH_TOKEN_TRANSPORT_HEADER") or "").strip() or "Authorization"
        if header_name.lower() == "authorization" and not credentials.lower().startswith("bearer "):
            return {header_name: f"Bearer {credentials}"}
        return {header_name: credentials}
    if lowered in ("basic", "chromadb.auth.basic_authn.basicauthclientprovider") or lowered.endswith(
        ".basicauthclientprovider"
    ):
        encoded = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {encoded}"}
    raise ValueError(
        f"Unsupported CHROMA_CLIENT_AUTH_PROVIDER={provider!r}; supported providers are "
        "TokenAuthClientProvider and BasicAuthClientProvider"
    )


def _is_ipv6_literal(host: str) -> bool:
    candidate = host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        return isinstance(ipaddress.ip_address(candidate), ipaddress.IPv6Address)
    except ValueError:
        return False


def _decode_ipv6_zone_for_socket(host: str) -> str:
    """Decode RFC 6874 '%25' zone delimiter to raw '%' for socket.getaddrinfo()."""
    bare = host.strip()
    if bare.startswith("[") and bare.endswith("]"):
        bare = bare[1:-1]
    if _is_ipv6_literal(bare) and "%25" in bare.lower():
        return re.sub(r"(?i)%25", "%", bare, count=1)
    return bare


def _format_host_for_url(host: str) -> str:
    bare = host.strip()
    if bare.startswith("[") and bare.endswith("]"):
        bare = bare[1:-1]
    if _is_ipv6_literal(bare):
        if "%" in bare and "%25" not in bare.lower():
            addr, zone = bare.split("%", 1)
            bare = f"{addr}%25{zone}"
        return f"[{bare}]"
    return bare


def resolve_chroma_endpoint(
    host: str,
    port: int,
    *,
    ssl_enabled: Optional[bool] = None,
) -> Tuple[str, str, int, bool]:
    """Resolve host/port or URL into ``(api_v2_url, probe_host, probe_port, use_ssl)``.

    Supports bare hostnames, IPv4, bare or bracketed IPv6 literals, and full
    ``http://`` or ``https://`` URLs (with optional path prefix).
    """
    raw_host = str(host or "").strip()
    if not raw_host:
        raise ValueError("Chroma host must not be empty")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in raw_host):
        raise ValueError(f"Invalid Chroma host: {_redact_url_for_error(raw_host)!r}")

    if "://" in raw_host:
        parsed = urllib.parse.urlparse(raw_host)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(f"Unsupported Chroma URL scheme: {parsed.scheme!r}")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError(
                "Embedded credentials in Chroma URL are not supported; "
                "configure CHROMA_CLIENT_AUTH_PROVIDER and CHROMA_CLIENT_AUTH_CREDENTIALS instead"
            )
        if parsed.query or parsed.fragment:
            raise ValueError(
                f"Chroma URL must not include query parameters or fragments: {_redact_url_for_error(raw_host)!r}"
            )
        if not parsed.hostname:
            raise ValueError(f"Invalid Chroma URL (missing hostname): {_redact_url_for_error(raw_host)!r}")
        if parsed.scheme == "http":
            tls_required = (
                bool(ssl_enabled)
                if ssl_enabled is not None
                else _parse_bool_env("CHROMA_SERVER_SSL_ENABLED", False)
            )
            if tls_required:
                raise ValueError(
                    f"Conflicting Chroma TLS configuration: plaintext URL {_redact_url_for_error(raw_host)!r} "
                    "cannot be used when TLS is enabled (CHROMA_SERVER_SSL_ENABLED / ssl_enabled=True)"
                )
            use_ssl = False
            scheme = "http"
        else:
            if ssl_enabled is False:
                raise ValueError(
                    f"Conflicting Chroma TLS configuration: explicit HTTPS URL {_redact_url_for_error(raw_host)!r} "
                    "cannot be downgraded with ssl_enabled=False"
                )
            use_ssl = True
            scheme = "https"
        probe_host = _decode_ipv6_zone_for_socket(parsed.hostname)
        try:
            parsed_port = parsed.port
        except ValueError:
            raise ValueError("Invalid Chroma port in URL") from None
        resolved_port = parsed_port if parsed_port is not None else (443 if scheme == "https" else 80)
        if not (1 <= resolved_port <= 65535):
            raise ValueError(f"Invalid Chroma port: {resolved_port}")
        netloc_host = _format_host_for_url(probe_host)
        if parsed_port is not None:
            netloc = f"{netloc_host}:{parsed_port}"
        else:
            netloc = netloc_host
        base_path = parsed.path.rstrip("/")
        if base_path.endswith(_API_V2_PREFIX):
            api_path = base_path
        else:
            api_path = f"{base_path}{_API_V2_PREFIX}"
        api_url = urllib.parse.urlunparse((scheme, netloc, api_path, "", "", ""))
        return api_url, probe_host, resolved_port, use_ssl

    if "@" in raw_host:
        raise ValueError(
            "Embedded credentials in Chroma host are not supported; "
            "configure CHROMA_CLIENT_AUTH_PROVIDER and CHROMA_CLIENT_AUTH_CREDENTIALS instead"
        )
    if "?" in raw_host or "#" in raw_host:
        raise ValueError(f"Invalid Chroma host: {_redact_url_for_error(raw_host)!r}")
    if "/" in raw_host:
        raise ValueError(
            f"Invalid Chroma host {_redact_url_for_error(raw_host)!r}: "
            "include an explicit http:// or https:// scheme for URLs"
        )

    use_ssl = bool(ssl_enabled) if ssl_enabled is not None else _parse_bool_env("CHROMA_SERVER_SSL_ENABLED", False)
    scheme = "https" if use_ssl else "http"

    probe_host = raw_host
    resolved_port = int(port)
    if raw_host.startswith("["):
        if "]" not in raw_host:
            raise ValueError(f"Malformed IPv6 host literal: {_redact_url_for_error(raw_host)!r}")
        bracket_end = raw_host.index("]")
        probe_host = _decode_ipv6_zone_for_socket(raw_host[1:bracket_end])
        if not _is_ipv6_literal(probe_host):
            raise ValueError(f"Malformed IPv6 host literal: {_redact_url_for_error(raw_host)!r}")
        remainder = raw_host[bracket_end + 1 :]
        if remainder.startswith(":") and remainder[1:].isdigit():
            resolved_port = int(remainder[1:])
        elif remainder:
            raise ValueError(f"Malformed IPv6 host literal: {_redact_url_for_error(raw_host)!r}")
    elif ":" in raw_host and not _is_ipv6_literal(raw_host):
        host_part, port_part = raw_host.rsplit(":", 1)
        if not host_part or not port_part.isdigit():
            raise ValueError(f"Invalid Chroma host/port: {_redact_url_for_error(raw_host)!r}")
        probe_host = host_part
        resolved_port = int(port_part)
    else:
        probe_host = _decode_ipv6_zone_for_socket(raw_host)

    if not (1 <= resolved_port <= 65535):
        raise ValueError(f"Invalid Chroma port: {resolved_port}")

    netloc = f"{_format_host_for_url(probe_host)}:{resolved_port}"
    api_url = f"{scheme}://{netloc}{_API_V2_PREFIX}"
    return api_url, probe_host, resolved_port, use_ssl


def endpoint_uses_env_proxy(api_url: str) -> bool:
    """Return True if ambient proxy env vars route ``api_url`` through a proxy."""
    parsed = urllib.parse.urlparse(api_url)
    host = parsed.hostname or ""
    if not host:
        return False
    proxies = urllib.request.getproxies()
    if not proxies:
        return False
    scheme = parsed.scheme.lower()
    if not (proxies.get(scheme) or proxies.get("all")):
        return False
    host_with_port = f"{host}:{parsed.port}" if parsed.port else host
    if urllib.request.proxy_bypass(host) or urllib.request.proxy_bypass(host_with_port):
        return False
    return True


def _normalize_json_value(value: Any) -> Any:
    """Convert NumPy scalars/arrays to native JSON types and reject non-finite floats."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Non-finite float value is not allowed: {value!r}")
        return value
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"Non-finite float value is not allowed: {fval!r}")
        return fval
    if isinstance(value, np.ndarray):
        return _normalize_json_value(value.tolist())
    if isinstance(value, Mapping):
        return {str(k): _normalize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_json_value(v) for v in value]
    raise TypeError(f"Unsupported value type for Chroma JSON payload: {type(value).__name__}")


def _encode_embeddings(embeddings: Any, *, as_base64: bool) -> Optional[List[Any]]:
    """Validate finiteness/shape and encode embeddings as base64 f32 or JSON float lists."""
    if embeddings is None:
        return None

    if isinstance(embeddings, np.ndarray):
        if embeddings.ndim == 1:
            rows: Sequence[Any] = [embeddings]
        elif embeddings.ndim == 2:
            rows = embeddings
        else:
            raise ValueError(f"Embeddings array must be 1D or 2D, got shape {embeddings.shape}")
    else:
        rows = list(embeddings)

    encoded: List[Any] = []
    expected_dim: Optional[int] = None

    for row in rows:
        if isinstance(row, np.ndarray):
            if row.ndim != 1:
                raise ValueError(f"Each embedding vector must be 1D, got shape {row.shape}")
            if row.dtype == np.bool_:
                raise ValueError("Embedding vector must contain numbers, not booleans")
            arr64 = np.asarray(row, dtype=np.float64)
            if arr64.size == 0:
                raise ValueError("Embedding vector must not be empty")
            if not np.all(np.isfinite(arr64)):
                raise ValueError("Embedding vector contains non-finite float (NaN or Inf)")
            dim = int(arr64.shape[0])
            if expected_dim is None:
                expected_dim = dim
            elif dim != expected_dim:
                raise ValueError(f"Inconsistent embedding dimensions in batch: {expected_dim} vs {dim}")
            with np.errstate(over="ignore", invalid="ignore"):
                arr32 = arr64.astype("<f4")
            if not np.all(np.isfinite(arr32)):
                raise ValueError("Embedding vector overflows finite float32 range")
            if as_base64:
                encoded.append(base64.b64encode(arr32.tobytes()).decode("ascii"))
            else:
                encoded.append(arr64.tolist())
        else:
            vals: List[float] = []
            for item in row:
                if isinstance(item, (bool, np.bool_)):
                    raise ValueError("Embedding vector must contain numbers, not booleans")
                fval = float(item)
                if not math.isfinite(fval):
                    raise ValueError("Embedding vector contains non-finite float (NaN or Inf)")
                vals.append(fval)
            if not vals:
                raise ValueError("Embedding vector must not be empty")
            dim = len(vals)
            if expected_dim is None:
                expected_dim = dim
            elif dim != expected_dim:
                raise ValueError(f"Inconsistent embedding dimensions in batch: {expected_dim} vs {dim}")
            try:
                packed = struct.pack(f"<{dim}f", *vals)
            except OverflowError as exc:
                raise ValueError("Embedding vector overflows finite float32 range") from exc
            arr32 = np.frombuffer(packed, dtype="<f4")
            if not np.all(np.isfinite(arr32)):
                raise ValueError("Embedding vector overflows finite float32 range")
            if as_base64:
                encoded.append(base64.b64encode(packed).decode("ascii"))
            else:
                encoded.append(vals)

    return encoded


def _to_id_list(ids: Sequence[str]) -> List[str]:
    if isinstance(ids, str):
        return [ids]
    return [str(item) for item in ids]


class ChromaCollection:
    """Narrow collection proxy matching the methods and result shapes Odysseus relies on."""

    def __init__(
        self,
        client: "ChromaHttpClient",
        collection_id: str,
        name: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.id = str(collection_id)
        self.name = str(name)
        self.metadata: Dict[str, Any] = dict(metadata) if isinstance(metadata, dict) else {}
        self._client = client

    def _path(self, suffix: str, client: Optional["ChromaHttpClient"] = None) -> str:
        c = client or self._client
        t = urllib.parse.quote(c.tenant, safe="")
        d = urllib.parse.quote(c.database, safe="")
        cid = urllib.parse.quote(self.id, safe="")
        return f"/tenants/{t}/databases/{d}/collections/{cid}/{suffix}"

    def _resolve_client(self, *, force_refresh: bool = False) -> "ChromaHttpClient":
        client = self._client
        if not force_refresh and not client.is_closing:
            return client
        resolver = client._client_resolver
        if resolver is None:
            return client
        try:
            fresh = resolver()
        except ChromaClientError:
            raise
        except Exception as exc:
            err_text = _scrub_error_detail(str(exc), secrets=client._configured_secrets)
            raise ChromaClientError(f"Chroma client unavailable after reset: {err_text}") from None
        self._client = fresh
        return fresh

    def _request(
        self,
        method: str,
        suffix: str,
        *,
        json_body: Any = None,
        params: Optional[Mapping[str, Any]] = None,
    ) -> Any:
        client = self._resolve_client()
        try:
            return client._request(method, self._path(suffix, client), json_body=json_body, params=params)
        except _ClientClosedError:
            if client._client_resolver is not None:
                fresh = self._resolve_client(force_refresh=True)
                return fresh._request(method, self._path(suffix, fresh), json_body=json_body, params=params)
            raise

    def count(self) -> int:
        resp = self._request("GET", "count")
        if isinstance(resp, bool) or not isinstance(resp, int):
            raise ChromaClientError(
                self._client._format_malformed_payload("Unexpected Chroma count response", resp)
            )
        return resp

    def get(
        self,
        ids: Optional[Sequence[str]] = None,
        where: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        where_document: Optional[Dict[str, Any]] = None,
        include: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        inc = list(_DEFAULT_GET_INCLUDE) if include is None else list(include)
        filtered_include = [item for item in inc if item != "data"]
        body: Dict[str, Any] = {
            "ids": _to_id_list(ids) if ids is not None else None,
            "where": where,
            "limit": limit,
            "offset": offset,
            "where_document": where_document,
            "include": filtered_include,
        }
        resp = self._request("POST", "get", json_body=body)
        if not isinstance(resp, dict):
            raise ChromaClientError(
                self._client._format_malformed_payload("Unexpected Chroma get response", resp)
            )
        raw_embeddings = resp.get("embeddings")
        if "embeddings" in inc and raw_embeddings is not None:
            embeddings: Any = np.array(raw_embeddings)
        else:
            embeddings = raw_embeddings
        return {
            "ids": resp.get("ids") if resp.get("ids") is not None else [],
            "embeddings": embeddings,
            "documents": resp.get("documents"),
            "uris": resp.get("uris"),
            "data": None,
            "metadatas": resp.get("metadatas"),
            "included": inc,
        }

    def add(
        self,
        ids: Sequence[str],
        embeddings: Any = None,
        metadatas: Optional[Sequence[Optional[Dict[str, Any]]]] = None,
        documents: Optional[Sequence[Optional[str]]] = None,
        uris: Optional[Sequence[Optional[str]]] = None,
    ) -> None:
        self._submit_write(
            "add",
            ids=ids,
            embeddings=embeddings,
            metadatas=metadatas,
            documents=documents,
            uris=uris,
        )

    def upsert(
        self,
        ids: Sequence[str],
        embeddings: Any = None,
        metadatas: Optional[Sequence[Optional[Dict[str, Any]]]] = None,
        documents: Optional[Sequence[Optional[str]]] = None,
        uris: Optional[Sequence[Optional[str]]] = None,
    ) -> None:
        self._submit_write(
            "upsert",
            ids=ids,
            embeddings=embeddings,
            metadatas=metadatas,
            documents=documents,
            uris=uris,
        )

    def update(
        self,
        ids: Sequence[str],
        embeddings: Any = None,
        metadatas: Optional[Sequence[Optional[Dict[str, Any]]]] = None,
        documents: Optional[Sequence[Optional[str]]] = None,
        uris: Optional[Sequence[Optional[str]]] = None,
    ) -> None:
        self._submit_write(
            "update",
            ids=ids,
            embeddings=embeddings,
            metadatas=metadatas,
            documents=documents,
            uris=uris,
        )

    def _submit_write(
        self,
        action: str,
        *,
        ids: Sequence[str],
        embeddings: Any,
        metadatas: Optional[Sequence[Optional[Dict[str, Any]]]],
        documents: Optional[Sequence[Optional[str]]],
        uris: Optional[Sequence[Optional[str]]],
    ) -> None:
        id_list = _to_id_list(ids)
        if not id_list:
            raise ValueError("Expected ids to be a non-empty sequence")

        if embeddings is not None and not isinstance(embeddings, (np.ndarray, list, tuple)):
            embedding_input: Any = list(embeddings)
        else:
            embedding_input = embeddings

        doc_list = list(documents) if documents is not None else None
        if doc_list is not None and len(doc_list) != len(id_list):
            raise ValueError(f"Length mismatch: {len(id_list)} ids vs {len(doc_list)} documents")

        meta_list = (
            [dict(m) if m is not None else None for m in metadatas]
            if metadatas is not None
            else None
        )
        if meta_list is not None and len(meta_list) != len(id_list):
            raise ValueError(f"Length mismatch: {len(id_list)} ids vs {len(meta_list)} metadatas")

        uri_list = list(uris) if uris is not None else None
        if uri_list is not None and len(uri_list) != len(id_list):
            raise ValueError(f"Length mismatch: {len(id_list)} ids vs {len(uri_list)} uris")

        def _attempt_write(client: "ChromaHttpClient") -> None:
            path = self._path(action, client)
            if client.is_closing:
                raise _ClientClosedError(f"Chroma HTTP client is closed (POST {path})")
            max_batch_size = client.get_max_batch_size()
            use_b64 = client.supports_base64_encoding()
            if client.is_closing:
                raise _ClientClosedError(f"Chroma HTTP client is closed (POST {path})")
            if max_batch_size is not None and len(id_list) > max_batch_size:
                raise ValueError(
                    f"Batch size {len(id_list)} exceeds maximum batch size {max_batch_size}"
                )

            encoded_embeddings = _encode_embeddings(embedding_input, as_base64=use_b64)
            if encoded_embeddings is not None and len(encoded_embeddings) != len(id_list):
                raise ValueError(
                    f"Length mismatch: {len(id_list)} ids vs {len(encoded_embeddings)} embeddings"
                )

            body: Dict[str, Any] = {
                "ids": id_list,
                "embeddings": encoded_embeddings,
                "metadatas": meta_list,
                "documents": doc_list,
                "uris": uri_list,
            }
            client._request("POST", path, json_body=body)

        client = self._resolve_client()
        try:
            _attempt_write(client)
        except _ClientClosedError:
            if client._client_resolver is not None:
                fresh = self._resolve_client(force_refresh=True)
                _attempt_write(fresh)
                return
            raise

    def delete(
        self,
        ids: Optional[Sequence[str]] = None,
        where: Optional[Dict[str, Any]] = None,
        where_document: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, int]:
        if ids is None and where is None and where_document is None:
            raise ValueError("At least one of ids, where, or where_document must be provided")
        body: Dict[str, Any] = {
            "ids": _to_id_list(ids) if ids is not None else None,
            "where": where,
            "where_document": where_document,
        }
        resp = self._request("POST", "delete", json_body=body)
        if resp is None:
            return {"deleted": 0}
        if not isinstance(resp, dict):
            raise ChromaClientError(
                self._client._format_malformed_payload("Unexpected Chroma delete response", resp)
            )
        raw_deleted = resp.get("deleted", 0)
        if raw_deleted is None:
            return {"deleted": 0}
        if isinstance(raw_deleted, bool) or not isinstance(raw_deleted, int):
            raise ChromaClientError(
                self._client._format_malformed_payload("Unexpected Chroma delete count", raw_deleted)
            )
        return {"deleted": raw_deleted}

    def query(
        self,
        query_embeddings: Any,
        n_results: int = 10,
        where: Optional[Dict[str, Any]] = None,
        where_document: Optional[Dict[str, Any]] = None,
        include: Optional[Sequence[str]] = None,
        ids: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        if query_embeddings is None:
            raise ValueError("query_embeddings must be provided")
        inc = list(_DEFAULT_QUERY_INCLUDE) if include is None else list(include)
        filtered_include = [item for item in inc if item != "data"]
        encoded_queries = _encode_embeddings(query_embeddings, as_base64=False)
        if not encoded_queries:
            raise ValueError("query_embeddings must not be empty")
        body: Dict[str, Any] = {
            "ids": _to_id_list(ids) if ids is not None else None,
            "query_embeddings": encoded_queries,
            "n_results": int(n_results),
            "where": where,
            "where_document": where_document,
            "include": filtered_include,
        }
        resp = self._request("POST", "query", json_body=body)
        if not isinstance(resp, dict):
            raise ChromaClientError(
                self._client._format_malformed_payload("Unexpected Chroma query response", resp)
            )
        raw_embeddings = resp.get("embeddings")
        if "embeddings" in inc and raw_embeddings is not None:
            if not isinstance(raw_embeddings, list):
                raise ChromaClientError(
                    self._client._format_malformed_payload(
                        "Unexpected Chroma query embeddings shape", raw_embeddings
                    )
                )
            embeddings: Any = [np.array(batch) for batch in raw_embeddings]
        else:
            embeddings = raw_embeddings
        return {
            "ids": resp.get("ids") if resp.get("ids") is not None else [[]],
            "embeddings": embeddings,
            "documents": resp.get("documents"),
            "uris": resp.get("uris"),
            "data": None,
            "metadatas": resp.get("metadatas"),
            "distances": resp.get("distances"),
            "included": inc,
        }


class ChromaHttpClient:
    """Pooled synchronous HTTP client for the Chroma v2 REST API."""

    def __init__(
        self,
        host: str = "localhost",
        port: int = 8100,
        *,
        ssl_enabled: Optional[bool] = None,
        ssl_verify: Optional[Union[bool, str]] = None,
        headers: Optional[Mapping[str, str]] = None,
        tenant: Optional[str] = None,
        database: Optional[str] = None,
        connect_timeout: float = 2.0,
        request_timeout: Optional[float] = None,
        keepalive_secs: float = DEFAULT_KEEPALIVE_SECS,
        transport: Optional[httpx.BaseTransport] = None,
        use_base64_embeddings: Optional[bool] = None,
        client_resolver: Optional[Callable[[], "ChromaHttpClient"]] = None,
    ) -> None:
        self.tenant = (tenant or os.getenv("CHROMA_TENANT") or DEFAULT_TENANT).strip() or DEFAULT_TENANT
        self.database = (database or os.getenv("CHROMA_DATABASE") or DEFAULT_DATABASE).strip() or DEFAULT_DATABASE
        self._api_url, self._probe_host, self._probe_port, self._ssl_enabled = resolve_chroma_endpoint(
            host, port, ssl_enabled=ssl_enabled
        )
        self._forced_base64 = use_base64_embeddings
        self._client_resolver = client_resolver
        self._preflight_lock = threading.Lock()
        self._preflight: Optional[Dict[str, Any]] = None
        self._lifecycle_lock = threading.Lock()
        self._inflight = 0
        self._closing = False
        self._closed = False

        req_timeout = (
            float(request_timeout)
            if request_timeout is not None
            else float(os.getenv("CHROMADB_REQUEST_TIMEOUT", str(DEFAULT_REQUEST_TIMEOUT)))
        )
        timeout = httpx.Timeout(
            connect=float(connect_timeout),
            read=req_timeout,
            write=req_timeout,
            pool=float(connect_timeout),
        )
        limits = httpx.Limits(keepalive_expiry=float(keepalive_secs))

        effective_verify = ssl_verify if ssl_verify is not None else _resolve_ssl_verify_from_env()
        client_kwargs: Dict[str, Any] = {
            "timeout": timeout,
            "limits": limits,
            "trust_env": True,
            "follow_redirects": False,
        }
        if effective_verify is not None:
            client_kwargs["verify"] = effective_verify
        if transport is not None:
            client_kwargs["transport"] = transport

        merged_headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": "Odysseus Chroma v2 HTTP Client",
        }
        auth_headers = _resolve_auth_headers_from_env()
        merged_headers.update(auth_headers)
        if headers:
            merged_headers.update(headers)
        self._configured_secrets = _collect_configured_secrets(auth_headers, headers)
        client_kwargs["headers"] = merged_headers

        self._http = httpx.Client(**client_kwargs)

    @property
    def api_url(self) -> str:
        return self._api_url

    @property
    def is_closing(self) -> bool:
        with self._lifecycle_lock:
            return self._closing or self._closed

    @property
    def is_closed(self) -> bool:
        with self._lifecycle_lock:
            return self._closed

    def close(self) -> None:
        should_close = False
        with self._lifecycle_lock:
            self._closing = True
            if self._inflight == 0 and not self._closed:
                self._closed = True
                should_close = True
        if should_close:
            self._http.close()

    def __enter__(self) -> "ChromaHttpClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @staticmethod
    def _encode_json_body(payload: Any) -> bytes:
        normalized = _normalize_json_value(payload)
        return json.dumps(
            normalized,
            allow_nan=False,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")

    def _format_malformed_payload(self, context: str, payload: Any) -> str:
        return _format_malformed_payload(context, payload, secrets=self._configured_secrets)

    def _decode_json_body(self, response: httpx.Response) -> Any:
        if not response.content:
            return None
        try:
            return json.loads(response.content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            err_text = _scrub_error_detail(str(exc), secrets=self._configured_secrets, max_len=256)
            raise ChromaClientError(
                f"Invalid JSON response from Chroma ({response.status_code}): {err_text}",
                status_code=response.status_code,
            ) from None

    def _raise_for_response(self, response: httpx.Response, *, is_heartbeat: bool = False) -> None:
        if 200 <= response.status_code < 300:
            return

        raw_trace_id = response.headers.get("chroma-trace-id")
        trace_id = (
            _scrub_error_detail(raw_trace_id, secrets=self._configured_secrets, max_len=128)
            if raw_trace_id
            else None
        )
        suffix = f" (trace ID: {trace_id})" if trace_id else ""

        if 300 <= response.status_code < 400:
            location = response.headers.get("location")
            loc_detail = f" to {_redact_url_for_error(location)}" if location else ""
            raise ChromaClientError(
                f"Unexpected HTTP redirect {response.status_code} from Chroma{loc_detail}; "
                f"redirects are not followed{suffix}",
                status_code=response.status_code,
                error_type="RedirectError",
                trace_id=trace_id,
            )

        error_type: Optional[str] = None
        detail = response.text

        try:
            parsed = json.loads(response.text)
            if isinstance(parsed, dict):
                if isinstance(parsed.get("error"), str):
                    error_type = parsed["error"]
                if isinstance(parsed.get("message"), str) and parsed["message"]:
                    detail = parsed["message"]
        except ValueError:
            pass

        scrubbed_detail = _scrub_error_detail(detail, secrets=self._configured_secrets) if detail else ""
        message = f"{scrubbed_detail}{suffix}" if scrubbed_detail else f"Chroma HTTP {response.status_code}{suffix}"

        if is_heartbeat and response.status_code in (404, 410):
            raise ChromaVersionError(
                f"Chroma server at {response.request.url} does not support the /api/v2 API "
                f"(HTTP {response.status_code}); Chroma 1.x is required.{suffix}",
                status_code=response.status_code,
                error_type=error_type,
                trace_id=trace_id,
            )

        if response.status_code == 404 or (
            response.status_code == 400 and error_type in _NOT_FOUND_ERROR_NAMES
        ):
            raise ChromaNotFoundError(
                message,
                status_code=response.status_code,
                error_type=error_type,
                trace_id=trace_id,
            )

        raise ChromaClientError(
            message,
            status_code=response.status_code,
            error_type=error_type,
            trace_id=trace_id,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: Optional[Mapping[str, Any]] = None,
        is_heartbeat: bool = False,
    ) -> Any:
        url = self._api_url + path
        kwargs: Dict[str, Any] = {}
        if params:
            kwargs["params"] = {k: v for k, v in params.items() if v is not None}
        if json_body is not None:
            kwargs["content"] = self._encode_json_body(json_body)

        with self._lifecycle_lock:
            if self._closing or self._closed:
                raise _ClientClosedError(f"Chroma HTTP client is closed ({method} {path})")
            self._inflight += 1

        try:
            try:
                response = self._http.request(method, url, **kwargs)
            except httpx.HTTPError as exc:
                raw_err = str(exc)
                if "invalid url in location header" in raw_err.lower():
                    err_text = "Invalid URL in redirect Location header"
                else:
                    err_text = _scrub_error_detail(raw_err, secrets=self._configured_secrets)
                raise ChromaClientError(f"Chroma HTTP request failed ({method} {path}): {err_text}") from None

            self._raise_for_response(response, is_heartbeat=is_heartbeat)
            return self._decode_json_body(response)
        finally:
            should_close = False
            with self._lifecycle_lock:
                self._inflight -= 1
                if self._closing and self._inflight == 0 and not self._closed:
                    self._closed = True
                    should_close = True
            if should_close:
                self._http.close()

    def heartbeat(self) -> int:
        resp = self._request("GET", "/heartbeat", is_heartbeat=True)
        if not isinstance(resp, dict) or "nanosecond heartbeat" not in resp:
            raise ChromaClientError(
                self._format_malformed_payload("Unexpected Chroma heartbeat response", resp)
            )
        raw_hb = resp["nanosecond heartbeat"]
        if isinstance(raw_hb, (bool, float)):
            raise ChromaClientError(
                self._format_malformed_payload("Unexpected Chroma heartbeat value", raw_hb)
            )
        try:
            return int(raw_hb)
        except (TypeError, ValueError):
            raise ChromaClientError(
                self._format_malformed_payload("Unexpected Chroma heartbeat value", raw_hb)
            ) from None

    def get_pre_flight_checks(self) -> Dict[str, Any]:
        with self._preflight_lock:
            if self._preflight is not None:
                return dict(self._preflight)
        try:
            resp = self._request("GET", "/pre-flight-checks")
        except ChromaNotFoundError as exc:
            if exc.status_code != 404:
                raise
            data: Dict[str, Any] = {}
        else:
            if not isinstance(resp, dict):
                raise ChromaClientError(
                    self._format_malformed_payload("Unexpected Chroma pre-flight-checks response", resp)
                )
            data = dict(resp)
        with self._preflight_lock:
            self._preflight = data
            return dict(self._preflight)

    def supports_base64_encoding(self) -> bool:
        if self._forced_base64 is not None:
            return self._forced_base64
        try:
            return bool(self.get_pre_flight_checks().get("supports_base64_encoding", False))
        except ChromaClientError:
            return False

    def get_max_batch_size(self) -> Optional[int]:
        try:
            raw = self.get_pre_flight_checks().get("max_batch_size")
        except ChromaClientError:
            return None
        if raw is None or isinstance(raw, (bool, float)):
            return None
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return None
        return val if val > 0 else None

    def _collection_from_response(self, resp: Any, op: str) -> ChromaCollection:
        if not isinstance(resp, dict):
            raise ChromaClientError(
                self._format_malformed_payload(f"Unexpected Chroma {op} response", resp)
            )
        col_id = resp.get("id")
        col_name = resp.get("name")
        if not isinstance(col_id, str) or not col_id or not isinstance(col_name, str) or not col_name:
            raise ChromaClientError(
                self._format_malformed_payload(f"Malformed Chroma {op} response (missing id or name)", resp)
            )
        return ChromaCollection(self, col_id, col_name, resp.get("metadata"))

    def get_collection(self, name: str) -> ChromaCollection:
        t = urllib.parse.quote(self.tenant, safe="")
        d = urllib.parse.quote(self.database, safe="")
        n = urllib.parse.quote(str(name), safe="")
        resp = self._request("GET", f"/tenants/{t}/databases/{d}/collections/{n}")
        return self._collection_from_response(resp, "get_collection")

    def get_or_create_collection(
        self,
        name: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> ChromaCollection:
        t = urllib.parse.quote(self.tenant, safe="")
        d = urllib.parse.quote(self.database, safe="")
        body: Dict[str, Any] = {
            "name": str(name),
            "metadata": dict(metadata) if metadata is not None else None,
            "configuration": None,
            "schema": None,
            "get_or_create": True,
        }
        resp = self._request("POST", f"/tenants/{t}/databases/{d}/collections", json_body=body)
        return self._collection_from_response(resp, "get_or_create_collection")

    def delete_collection(self, name: str) -> None:
        t = urllib.parse.quote(self.tenant, safe="")
        d = urllib.parse.quote(self.database, safe="")
        n = urllib.parse.quote(str(name), safe="")
        self._request("DELETE", f"/tenants/{t}/databases/{d}/collections/{n}")
