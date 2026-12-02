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
from typing import Any, Dict, Optional
from urllib.parse import urlparse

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
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            if method == "GET":
                resp = await client.get(request_url, params=payload, headers=request_headers)
            elif kind == "form":
                resp = await client.post(request_url, data=payload, headers=request_headers)
            else:
                resp = await client.post(request_url, json=payload, headers=request_headers)
            if resp.status_code != 200:
                detail = resp.text[:300]
                return {"error": f"Image server failed ({resp.status_code}): {detail}"}
            result = _extract_image_bytes(cfg, resp)
            if result.get("image_url"):
                from src.url_safety import check_outbound_url

                ok, reason = check_outbound_url(result["image_url"])
                if not ok:
                    return {"error": f"Image server returned unsafe image URL: {reason}"}
                try:
                    dl = await client.get(result["image_url"])
                    if dl.status_code == 200 and dl.content:
                        return {"image_bytes": dl.content}
                except Exception:
                    pass
                return result
            return result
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
