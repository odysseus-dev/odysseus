"""Adapter for image servers that do not implement OpenAI /images/generations.

The endpoint stores a small JSON config (``model_endpoints.image_api``)::

    {
      "path": "/generate",
      "method": "GET",
      "request": "params",          // params | json | form
      "response": "image",          // image | b64_json | url
      "model": "my-model",          // shown in model pickers
      "model_field": "",            // optional request field for the model id
      "steps": 20,                  // optional, only sent when a field is mapped
      "fields": {
        "prompt": "prompt",
        "negative_prompt": "negative_prompt",
        "width": "width",
        "height": "height",
        "steps": "steps",
        "seed": "seed"
      }
    }

Nothing in this module knows provider names, model names, or hosts. The path is
resolved against the endpoint origin (e.g. ``/generate`` for a URL whose base is
``http://host:port/v1``).
"""

from __future__ import annotations

import base64
import json
import os
from typing import Any, Dict, Optional
from urllib.parse import urljoin, urlparse

import httpx

_FIELD_KEYS = ("prompt", "negative_prompt", "width", "height", "steps", "seed")
_DEFAULT_FIELDS = {key: key for key in _FIELD_KEYS}


def parse_config(raw: Any) -> Optional[Dict[str, Any]]:
    """Return a normalized config dict, or None when unset/invalid."""
    if not raw:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return None
    if not isinstance(raw, dict):
        return None
    path = str(raw.get("path") or "").strip()
    if not path.startswith("/"):
        return None
    method = str(raw.get("method") or "POST").strip().upper()
    if method not in ("GET", "POST"):
        return None
    request = str(raw.get("request") or ("params" if method == "GET" else "json")).strip().lower()
    if request not in ("params", "json", "form"):
        return None
    response = str(raw.get("response") or "image").strip().lower()
    if response not in ("image", "b64_json", "url"):
        return None
    fields = dict(_DEFAULT_FIELDS)
    custom_fields = raw.get("fields")
    if isinstance(custom_fields, dict):
        for key in _FIELD_KEYS:
            value = custom_fields.get(key)
            if isinstance(value, str) and value.strip():
                fields[key] = value.strip()
    cfg: Dict[str, Any] = {
        "path": path,
        "method": method,
        "request": request,
        "response": response,
        "fields": fields,
        "model": str(raw.get("model") or "").strip(),
        "model_field": str(raw.get("model_field") or "").strip(),
    }
    if raw.get("steps") is not None:
        try:
            cfg["steps"] = int(raw["steps"])
        except (TypeError, ValueError):
            pass
    return cfg


def config_model_id(cfg: Optional[Dict[str, Any]]) -> str:
    return str((cfg or {}).get("model") or "").strip()


def config_for_url(url: str, owner: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Find the image_api config for the endpoint behind a chat-completions URL."""
    try:
        from core.database import SessionLocal, ModelEndpoint
    except Exception:
        return None
    base = (url or "").split("/chat/completions")[0].split("/v1/messages")[0].rstrip("/")
    if not base:
        return None
    db = SessionLocal()
    try:
        rows = (
            db.query(ModelEndpoint)
            .filter(ModelEndpoint.image_api.isnot(None))
            .all()
        )
        best = None
        best_len = -1
        for row in rows:
            row_base = (row.base_url or "").rstrip("/")
            if not row_base:
                continue
            if owner and getattr(row, "owner", None) and row.owner != owner:
                continue
            if base == row_base or base.startswith(row_base + "/") or row_base.startswith(base + "/"):
                if len(row_base) > best_len:
                    cfg = parse_config(row.image_api)
                    if cfg:
                        best = cfg
                        best_len = len(row_base)
        return best
    finally:
        db.close()


def _build_request(cfg: Dict[str, Any], *, prompt: str, size: str, model_id: str):
    try:
        width, height = (int(v) for v in str(size or "").lower().split("x"))
    except (TypeError, ValueError):
        width, height = 1024, 1024
    values = {
        "prompt": prompt,
        "negative_prompt": "",
        "width": width,
        "height": height,
    }
    if cfg.get("steps") is not None:
        values["steps"] = cfg["steps"]
    fields = cfg.get("fields") or {}
    payload = {}
    for key, value in values.items():
        name = fields.get(key)
        if name and (value != "" or key == "prompt"):
            payload[name] = value
    model_field = cfg.get("model_field")
    if model_field and model_id:
        payload[model_field] = model_id
    return payload, width, height


def _extract_image_bytes(cfg: Dict[str, Any], response: httpx.Response) -> Dict[str, Any]:
    kind = cfg.get("response")
    if kind == "image":
        if response.status_code != 200 or not response.content:
            return {"error": f"Image server returned {response.status_code} with no image"}
        return {"image_bytes": response.content}

    try:
        data = response.json()
    except ValueError:
        return {"error": "Image server returned a non-JSON response"}

    def _first(value):
        if isinstance(value, list) and value:
            return value[0]
        return value

    node = _first(data.get("data") if isinstance(data, dict) else None)
    if not isinstance(node, dict):
        node = data if isinstance(data, dict) else {}
    if kind == "b64_json":
        raw = node.get("b64_json") or node.get("image") or data.get("b64_json")
        if not isinstance(raw, str) or not raw:
            return {"error": "Image server response had no b64_json image"}
        if raw.startswith("data:") and "," in raw:
            raw = raw.split(",", 1)[1]
        try:
            return {"image_bytes": base64.b64decode(raw)}
        except Exception:
            return {"error": "Image server returned invalid base64 image data"}
    url = node.get("url") or data.get("url")
    if not isinstance(url, str) or not url:
        return {"error": "Image server response had no image URL"}
    return {"image_url": url}


_MAX_REDIRECTS = 3
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


def _block_private_for(*, model_endpoint: bool) -> bool:
    block = os.getenv("IMAGE_BLOCK_PRIVATE_IPS", "false").lower() == "true"
    if model_endpoint:
        block |= os.getenv("MODELENDPOINT_BLOCK_PRIVATE_IPS", "false").lower() == "true"
    return block


def _strip_sensitive_headers(headers: Dict[str, str]) -> Dict[str, str]:
    sensitive = {"authorization", "proxy-authorization", "x-api-key", "api-key", "cookie"}
    return {k: v for k, v in headers.items() if k.lower() not in sensitive}


async def _send_checked(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    form_data: Optional[Dict[str, Any]] = None,
    model_endpoint: bool = False,
) -> httpx.Response:
    """Issue an HTTP request with explicit per-hop URL validation on redirects."""
    from src.url_safety import check_outbound_url

    block_private = _block_private_for(model_endpoint=model_endpoint)
    current_url = url
    current_method = method.upper()
    current_headers = dict(headers or {})
    current_params = params
    current_json = json_body
    current_form = form_data

    for hop in range(_MAX_REDIRECTS + 1):
        ok, reason = check_outbound_url(current_url, block_private=block_private)
        if not ok:
            raise PermissionError(f"Unsafe image URL blocked: {reason}")
        kwargs: Dict[str, Any] = {"headers": current_headers}
        if current_method == "GET":
            if current_params is not None:
                kwargs["params"] = current_params
        else:
            if current_form is not None:
                kwargs["data"] = current_form
            elif current_json is not None:
                kwargs["json"] = current_json
        resp = await client.request(current_method, current_url, **kwargs)
        if resp.status_code not in _REDIRECT_STATUSES:
            return resp
        location = resp.headers.get("location")
        if not location:
            return resp
        if hop >= _MAX_REDIRECTS:
            raise PermissionError("Image server exceeded maximum redirect limit")
        next_url = urljoin(current_url, location)
        prev_origin = urlparse(current_url)
        next_origin = urlparse(next_url)
        if (prev_origin.scheme, prev_origin.netloc) != (next_origin.scheme, next_origin.netloc):
            current_headers = _strip_sensitive_headers(current_headers)
        if resp.status_code in (301, 302, 303):
            current_method = "GET"
            current_params = None
            current_json = None
            current_form = None
        current_url = next_url
    raise PermissionError("Image server exceeded maximum redirect limit")


async def generate_image(
    cfg: Dict[str, Any],
    *,
    base_url: str,
    prompt: str,
    size: str,
    model_id: str,
    headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Call a custom image endpoint. Returns image_bytes/image_url or error."""
    from src.url_safety import image_http_client

    parsed = urlparse(base_url)
    if not parsed.scheme or not parsed.netloc:
        return {"error": "Invalid image endpoint URL"}
    request_url = f"{parsed.scheme}://{parsed.netloc}{cfg['path']}"
    payload, _, _ = _build_request(cfg, prompt=prompt, size=size, model_id=model_id)
    request_headers = {k: v for k, v in (headers or {}).items() if k.lower() != "content-type"}
    method = cfg.get("method", "POST")
    kind = cfg.get("request", "json")
    timeout = httpx.Timeout(connect=30.0, read=300.0, write=30.0, pool=30.0)
    try:
        async with image_http_client(timeout=timeout, model_endpoint=True) as client:
            resp = await _send_checked(
                client,
                method,
                request_url,
                headers=request_headers,
                params=payload if method == "GET" else None,
                form_data=payload if (method != "GET" and kind == "form") else None,
                json_body=payload if (method != "GET" and kind != "form") else None,
                model_endpoint=True,
            )
            if resp.status_code != 200:
                detail = resp.text[:300]
                return {"error": f"Image server failed ({resp.status_code}): {detail}"}
            result = _extract_image_bytes(cfg, resp)
        if result.get("image_url"):
            async with image_http_client(timeout=timeout, model_endpoint=False) as dl_client:
                try:
                    dl = await _send_checked(
                        dl_client,
                        "GET",
                        result["image_url"],
                        model_endpoint=False,
                    )
                    if dl.status_code == 200 and dl.content:
                        return {"image_bytes": dl.content}
                except PermissionError as exc:
                    return {"error": f"Image server returned unsafe image URL: {exc}"}
                except Exception:
                    pass
                return result
        return result
    except PermissionError as exc:
        return {"error": str(exc)}
    except httpx.TimeoutException:
        return {"error": "Image server timed out"}
    except Exception as exc:
        return {"error": f"Image server request failed: {exc}"}


def is_custom_image_model(model_name: str, owner: Optional[str] = None) -> bool:
    """True when a model id belongs to an endpoint with a custom image API."""
    name = str(model_name or "").strip()
    if not name:
        return False
    try:
        from core.database import SessionLocal, ModelEndpoint
    except Exception:
        return False
    db = SessionLocal()
    try:
        rows = db.query(ModelEndpoint).filter(ModelEndpoint.image_api.isnot(None)).all()
        leaf = name.split("/")[-1].lower()
        for row in rows:
            if owner and getattr(row, "owner", None) and row.owner != owner:
                continue
            cfg = parse_config(row.image_api)
            if not cfg:
                continue
            known = {config_model_id(cfg)}
            for raw in (getattr(row, "pinned_models", None), getattr(row, "cached_models", None)):
                if not raw:
                    continue
                try:
                    items = json.loads(raw) if isinstance(raw, str) else raw
                except (TypeError, ValueError):
                    items = []
                if isinstance(items, list):
                    known.update(str(item) for item in items)
            if any(k and (name == k or leaf == k.split("/")[-1].lower()) for k in known):
                return True
        return False
    finally:
        db.close()
