"""Cookbook (model serving) tool domain — slice 1 (#4082/#4071).

Download, serve, list, stop, tail, search, adopt and cache HuggingFace / model
serving operations, plus their private helpers. Extracted verbatim from
``src.tool_implementations.py``; this module is re-exported by the facade.

Shared constants ``_internal_headers`` and ``_INTERNAL_BASE`` still live in
``src.tool_implementations`` (used by many domains); each function that needs
them does a function-local import to avoid a top-level circular dependency,
matching the system-domain split.
"""
import asyncio
import contextlib
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from core import platform_compat
from routes._validators import validate_remote_host, validate_ssh_port

from src.tools._common import _parse_tool_args

logger = logging.getLogger(__name__)


def _string_arg(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _validate_cookbook_ssh_target(remote_host: Any, ssh_port: Any = "") -> tuple[str, str]:
    remote = validate_remote_host(_string_arg(remote_host) or None) or ""
    sport = validate_ssh_port(_string_arg(ssh_port) or None) or ""
    return remote, sport


def _cookbook_label_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _cookbook_is_exact_repo_id(value: Any) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", str(value or "").strip()))


_HF_OFFICIAL_AUTHOR_ALIASES: Dict[str, str] = {
    "qwen": "Qwen",
    "qwen2": "Qwen",
    "qwen3": "Qwen",
    "qwen4": "Qwen",
    "deepseek": "deepseek-ai",
    "deepseek-ai": "deepseek-ai",
    "llama": "meta-llama",
    "meta": "meta-llama",
    "meta-llama": "meta-llama",
    "mistral": "mistralai",
    "mixtral": "mistralai",
    "codestral": "mistralai",
    "mistralai": "mistralai",
    "gemma": "google",
    "google": "google",
    "phi": "microsoft",
    "microsoft": "microsoft",
    "nemotron": "nvidia",
    "nvidia": "nvidia",
    "gpt-oss": "openai",
    "openai": "openai",
    "kimi": "moonshotai",
    "moonshot": "moonshotai",
    "moonshotai": "moonshotai",
    "stable-diffusion": "stabilityai",
    "stability": "stabilityai",
    "stabilityai": "stabilityai",
    "falcon": "tiiuae",
    "tii": "tiiuae",
    "tiiuae": "tiiuae",
    "granite": "ibm-granite",
    "ibm": "ibm-granite",
    "allenai": "allenai",
    "olmo": "allenai",
    "huggingfacetb": "HuggingFaceTB",
    "smollm": "HuggingFaceTB",
}


_HF_SEARCH_STOPWORDS = {
    "a", "an", "and", "are", "best", "by", "can", "find", "for", "from",
    "hf", "hugging", "huggingface", "in", "is", "latest", "link", "me",
    "model", "models", "new", "newest", "official", "on", "out", "recent",
    "released", "search", "show", "the", "there", "to", "what", "with",
}


_HF_QUANT_TERMS = {
    "awq", "gguf", "gptq", "exl2", "mlx", "fp8", "fp4", "int8", "int4",
    "q8", "q6", "q5", "q4", "q3", "q2", "quant", "quantized", "quantization",
    "4bit", "8bit",
}


def _hf_official_author_for_query(query: str) -> Optional[str]:
    q = str(query or "").strip()
    if _cookbook_is_exact_repo_id(q):
        return q.split("/", 1)[0]
    lowered = q.lower()
    for alias, author in sorted(_HF_OFFICIAL_AUTHOR_ALIASES.items(), key=lambda item: len(item[0]), reverse=True):
        if re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", lowered):
            return author
    return None


def _hf_query_mentions_quant(query: str) -> bool:
    lowered = str(query or "").lower()
    return any(re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", lowered) for term in _HF_QUANT_TERMS)


def _hf_query_terms(query: str, author: str = "") -> List[str]:
    lowered = str(query or "").lower()
    author_bits = {author.lower()}
    author_bits.update(k for k, v in _HF_OFFICIAL_AUTHOR_ALIASES.items() if v.lower() == author.lower())
    terms: List[str] = []
    for term in re.findall(r"[a-z0-9]+(?:\.[a-z0-9]+)?", lowered):
        if term in _HF_SEARCH_STOPWORDS or term in author_bits:
            continue
        if term not in terms:
            terms.append(term)
    return terms


def _hf_row_text(row: Dict[str, Any]) -> str:
    parts = [
        row.get("id"),
        row.get("modelId"),
        row.get("pipeline_tag"),
        row.get("library_name"),
        " ".join(str(t) for t in (row.get("tags") or []) if t),
    ]
    return " ".join(str(p or "") for p in parts).lower()


def _hf_model_matches_terms(row: Dict[str, Any], terms: List[str]) -> bool:
    if not terms:
        return True
    haystack = _hf_row_text(row)
    return all(term in haystack for term in terms)


def _hf_model_is_quant_variant(row: Dict[str, Any]) -> bool:
    haystack = _hf_row_text(row)
    return any(re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", haystack) for term in _HF_QUANT_TERMS)


def _hf_format_model_search_output(models: List[Dict[str, Any]], query: str, official_author: str = "") -> str:
    scope = f" official {official_author} model(s)" if official_author else " model(s)"
    lines = [f"Found {len(models)}{scope} for {query!r}:" if query else f"Found {len(models)}{scope}:"]
    for m in models:
        repo_id = str(m.get("id") or m.get("modelId") or "?")
        bits = []
        if m.get("pipeline_tag"):
            bits.append(str(m["pipeline_tag"]))
        if m.get("downloads") is not None:
            bits.append(f"{m['downloads']} downloads")
        if m.get("likes") is not None:
            bits.append(f"{m['likes']} likes")
        if m.get("lastModified"):
            bits.append(f"updated {m['lastModified']}")
        suffix = f" ({'; '.join(bits)})" if bits else ""
        lines.append(f"- {repo_id}{suffix}\n  URL: https://huggingface.co/{repo_id}")
    return "\n".join(lines)


def _cookbook_match_saved_preset(query: str, presets: List[Any], host: str = "") -> Optional[Dict[str, Any]]:
    """Resolve a user-facing model label to a saved serve preset.

    The launch agent should be callable directly. If the model says
    `repo_id="Qwen3.6-27B-AEON"` because the user used the short UI label, do
    not force it through `list_serve_presets`; match the saved preset inside
    the autopilot and let `do_serve_preset` reuse the known-good command.
    """
    q = _cookbook_label_key(query)
    if not q:
        return None
    host = str(host or "")
    exact_repo = _cookbook_is_exact_repo_id(query)
    candidates: List[tuple[int, Dict[str, Any]]] = []
    for p in presets or []:
        if not isinstance(p, dict):
            continue
        name = str(p.get("name") or "")
        model = str(p.get("model") or p.get("modelId") or "")
        phost = str(p.get("host") or p.get("remoteHost") or "")
        haystacks = [_cookbook_label_key(name), _cookbook_label_key(model)]
        if exact_repo:
            # If the user gave a real HF repo, only reuse a preset that names
            # that exact repo/label. A substring match here is dangerous:
            # cyankiwi/Qwen3.5-122B-A10B-AWQ-8bit must not launch the saved
            # generic Qwen/Qwen3.5-122B-A10B preset.
            if not any(h and q == h for h in haystacks):
                continue
        else:
            if not any(h and (q == h or q in h or h in q) for h in haystacks):
                continue
        score = 10
        if host and phost == host:
            score += 20
        if q in haystacks:
            score += 10
        candidates.append((score, p))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


async def _cookbook_servers() -> Dict[str, Any]:
    """Return the cookbook's configured servers + the currently-selected
    default host. Shape: {default_host, hosts: [{host, platform, env, envPath}]}.
    The agent uses this to route downloads/serves to the right machine
    instead of silently defaulting to localhost."""
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"{_INTERNAL_BASE}/api/cookbook/state", headers=_internal_headers())
            state = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    except Exception:
        return {"default_host": "", "hosts": []}
    env = (state or {}).get("env") or {}
    if not isinstance(env, dict):
        return {"default_host": "", "hosts": []}
    hosts = []
    for s in (env.get("servers") or []):
        if isinstance(s, dict):
            hosts.append({
                "name": s.get("name") or "",
                "host": s.get("host") or "",   # "" = Local
                "platform": s.get("platform") or "",
                "env": s.get("env") or "",
                "envPath": s.get("envPath") or "",
                "port": s.get("port") or "",
            })
    return {"default_host": env.get("remoteHost") or "", "hosts": hosts}


async def _resolve_cookbook_host(name_or_host: str) -> str:
    """Map a friendly server NAME ('gpu-box', 'workstation') to its ssh host
    string ('user@192.0.2.10'). If the input already looks like an
    ssh host (contains '@' or matches a known host), or matches nothing,
    it's returned unchanged. 'local'/'localhost' → '' (this machine)."""
    if not name_or_host:
        return ""
    val = name_or_host.strip()
    low = val.lower()
    if low in ("local", "localhost", "this machine", "here"):
        return ""
    servers = await _cookbook_servers()
    # Exact host match → already an ssh host
    for h in servers.get("hosts") or []:
        if h.get("host") and h["host"] == val:
            return val
    # Name match (case-insensitive)
    for h in servers.get("hosts") or []:
        if (h.get("name") or "").lower() == low:
            return h.get("host") or ""   # "" for the Local entry
    # Substring name match as a fallback
    for h in servers.get("hosts") or []:
        if low and low in (h.get("name") or "").lower():
            return h.get("host") or ""
    # No match — assume the caller passed a raw host/alias; return as-is
    # (ssh can resolve aliases from ~/.ssh/config).
    return val


async def _cookbook_env_for_host(host: str) -> Dict[str, Any]:
    """Resolve env_prefix / gpus / platform / hf_token / ssh_port for a
    given host by looking it up in cookbook_state.env. The user
    configures these per-host in the Cookbook UI; without them, raw
    `vllm serve …` fails with 'command not found' because vLLM lives
    inside a venv that has to be sourced first.

    Returns a dict with keys ready to drop into the /api/model/serve
    payload: env_prefix, gpus, platform, hf_token, ssh_port.
    Falls back to the top-level env settings if no per-host entry exists.
    """
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    headers = _internal_headers()
    state: Dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"{_INTERNAL_BASE}/api/cookbook/state", headers=headers)
            state = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    except Exception as e:
        logger.debug(f"cookbook env lookup failed for host={host!r}: {e}")
        return {}
    if not isinstance(state, dict):
        return {}
    env_root = state.get("env") or {}
    if not isinstance(env_root, dict):
        return {}

    # Per-host entry takes precedence over top-level.
    per_host: Dict[str, Any] = {}
    for s in (env_root.get("servers") or []):
        if isinstance(s, dict) and (s.get("host") or "") == (host or ""):
            per_host = s
            break

    env_kind = per_host.get("env") or env_root.get("env") or "none"
    env_path = per_host.get("envPath") or env_root.get("envPath") or ""
    platform = (
        per_host.get("platform")
        or (env_root.get("hostPlatform") if not host else "")
        or env_root.get("platform")
        or "linux"
    )
    ssh_port = per_host.get("sshPort") or per_host.get("port") or env_root.get("sshPort") or ""

    env_prefix = ""
    if env_kind == "venv" and env_path:
        if platform == "windows":
            activate = env_path if env_path.endswith("\\Scripts\\Activate.ps1") else env_path.rstrip("\\") + "\\Scripts\\Activate.ps1"
            # PowerShell single-quoted literal, as the Cookbook UI emits it:
            # the route parses prefixes POSIX-style, which would otherwise
            # consume the path's backslashes as escapes.
            env_prefix = "& '" + activate.replace("'", "''") + "'"
        else:
            activate = env_path if env_path.endswith("/bin/activate") else env_path.rstrip("/") + "/bin/activate"
            env_prefix = f"source {activate}"
    elif env_kind == "conda" and env_path:
        if platform == "windows":
            env_prefix = f"conda activate {env_path}"
        else:
            env_prefix = f'eval "$(conda shell.bash hook)" && conda activate {env_path}'

    from routes.cookbook_helpers import load_stored_hf_token
    return {
        "env_prefix": env_prefix,
        "env_type": env_kind,
        "env_path": env_path,
        "gpus": env_root.get("gpus") or "",
        "platform": platform,
        "hf_token": load_stored_hf_token(),
        "ssh_port": ssh_port,
    }


def _infer_serve_port(cmd: str) -> int:
    """Infer likely listen port from a serve command."""
    if not cmd:
        return 8080
    for pattern in (
        r"--port(?:=|\s+)(\d+)",
        r"(?:^|\s)-p(?:=|\s+)(\d+)",
        r"OLLAMA_HOST\s*=\s*(?:['\"])?(?:\[[^\]]{1,253}\]|[^:\s'\"]{1,253}):(\d+)(?:['\"])?",
    ):
        match = re.search(pattern, cmd, re.IGNORECASE)
        if match:
            port = int(match.group(1))
            if 1 <= port <= 65535:
                return port
    if re.search(r"\bollama\s+serve\b", cmd, re.IGNORECASE):
        return 11434
    if re.search(r"\bdocker\s+exec\s+(?:ollama-rocm|ollama-test)\b", cmd, re.IGNORECASE):
        return 11434
    return 8080


def _serve_response_metadata(data: Dict[str, Any], fallback_cmd: str) -> tuple[str, Optional[int]]:
    """Return server-authoritative launch metadata with safe fallbacks."""
    raw_cmd = data.get("effective_cmd")
    effective_cmd = raw_cmd.strip() if isinstance(raw_cmd, str) else ""
    if not effective_cmd:
        effective_cmd = (fallback_cmd or "").strip()

    runtime_port: Optional[int] = None
    try:
        candidate = int(data.get("runtime_port"))
        if 1 <= candidate <= 65535:
            runtime_port = candidate
    except (TypeError, ValueError):
        pass
    return effective_cmd, runtime_port


def _infer_serve_host(host: str | None) -> tuple[str, bool]:
    """Return (host, container_local) for registering a served endpoint."""
    if not (host or "").strip():
        return "localhost", True
    base_host = host.split("@", 1)[-1] if "@" in host else host
    return base_host, False


async def _ensure_served_endpoint(
    *,
    model: str,
    cmd: str,
    host: str | None,
    runtime_port: int | None = None,
) -> Dict[str, Any]:
    """Register/fetch a model endpoint for a running serve session."""
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    endpoint_host, container_local = _infer_serve_host(host)
    port = runtime_port if runtime_port is not None else _infer_serve_port(cmd)
    base_url = f"http://{endpoint_host}:{port}/v1"
    short_name = model.split("/")[-1] if "/" in model else model
    is_image = "diffusion_server.py" in (cmd or "") or "mlx_image_server.py" in (cmd or "")
    payload = {
        "name": short_name if not is_image else f"{short_name} (image)",
        "base_url": base_url,
        "skip_probe": "true",
        "model_type": "image" if is_image else "llm",
        "container_local": "true" if container_local else "false",
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{_INTERNAL_BASE}/api/model-endpoints",
                data=payload,
                headers=_internal_headers(),
            )
            data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        if resp.status_code >= 400:
            logger.debug(
                f"ensure endpoint failed for {model!r}: status={resp.status_code} data={data}"
            )
            return {"added": False, "endpoint_id": "", "base_url": base_url, "error": data}
        ep_id = data.get("id") if isinstance(data, dict) else None
        return {
            "added": bool(ep_id),
            "endpoint_id": ep_id or "",
            "base_url": base_url,
            "data": data,
        }
    except Exception as e:
        logger.debug(f"ensure endpoint exception for {model!r}: {e}")
        return {"added": False, "endpoint_id": "", "base_url": base_url, "error": str(e)}


async def _cookbook_register_task(
    session_id: str,
    model: str,
    host: str,
    cmd: str,
    task_type: str = "serve",
    *,
    endpoint_added: bool = False,
    endpoint_id: str = "",
    runtime_port: int | None = None,
    platform: str = "",
    ssh_port: str = "",
) -> bool:
    """Append a task entry to cookbook_state.json after the agent
    launches via /api/model/serve or /api/model/download. The route
    spawns tmux but leaves state-writing to the UI; the agent needs to
    do that here so the task shows up in the Cookbook tab.
    Returns True on success, False if the write failed (best-effort)."""
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    import time as _time
    headers = _internal_headers()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"{_INTERNAL_BASE}/api/cookbook/state", headers=headers)
            state = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    except Exception as e:
        logger.debug(f"cookbook state read failed: {e}")
        return False
    if not isinstance(state, dict):
        state = {}
    tasks = state.get("tasks") if isinstance(state.get("tasks"), list) else []
    # Skip duplicate (same session_id) entries
    if any(isinstance(t, dict) and t.get("sessionId") == session_id for t in tasks):
        return True
    display_name = model.split("/")[-1] if "/" in model else model
    # Placeholder output — the cookbook UI's CSS hides empty <pre>
    # via `.cookbook-output-pre:empty { display: none }`, so an
    # empty-string output makes the expansion appear broken until the
    # frontend's reconnect-polling loop captures tmux output. A short
    # placeholder gives the user something to see immediately; it gets
    # replaced by real tmux output within a few seconds.
    target = f"{host}:" if host else "local:"
    placeholder = (
        f"Launched via agent — waiting for tmux output…\n"
        f"  session: {session_id}\n"
        f"  target:  {target}{(cmd.split() or [''])[0] if cmd else ''}\n"
        f"  cmd:     {cmd[:200]}{'…' if len(cmd) > 200 else ''}"
    )
    task_payload = {
        "repo_id": model,
        "remote_host": host or "",
        "_cmd": cmd,
    }
    if runtime_port is not None:
        task_payload["runtime_port"] = str(runtime_port)
    if platform:
        task_payload["platform"] = platform
    if ssh_port:
        task_payload["ssh_port"] = str(ssh_port)
    tasks.append({
        "id": session_id,
        "sessionId": session_id,
        "name": display_name,
        "modelId": model,
        "type": task_type,
        "status": "running",
        "output": placeholder,
        "ts": int(_time.time() * 1000),
        "payload": task_payload,
        "remoteHost": host or "",
        "sshPort": str(ssh_port or ""),
        "platform": platform or "linux",
        "_serveReady": False,
        "_endpointAdded": bool(endpoint_added),
        "_endpointId": endpoint_id or "",
    })
    state["tasks"] = tasks
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{_INTERNAL_BASE}/api/cookbook/state",
                                  json=state, headers=headers)
        return r.status_code < 400
    except Exception as e:
        logger.debug(f"cookbook state write failed: {e}")
        return False




# Patterns for detecting running LLM/diffusion model servers outside
# the cookbook's task tracker. Each entry: (label, substring-list).
# Match is case-insensitive against the FULL cmdline. First-match wins.
_MODEL_PROCESS_PATTERNS = [
    ("vLLM",            ["vllm.entrypoints", "vllm serve", "/vllm/", "vllm-openai"]),
    ("SGLang",          ["sglang.launch_server", "sglang/launch_server"]),
    ("MLX Image",       ["mlx_image_server.py", "mflux-generate-qwen", "mflux-generate"]),
    ("MLX",             ["mlx_lm.server", "mlx-lm"]),
    ("llama.cpp",       ["llama-server", "llama_cpp_server", "llamacppserver"]),
    ("Ollama",          ["ollama serve", "ollama runner", "/ollama "]),
    ("ComfyUI",         ["comfyui/main.py", "/ComfyUI/main.py", "ComfyUI"]),
    ("A1111 WebUI",     ["stable-diffusion-webui/webui", "stable-diffusion-webui/launch", "webui.sh"]),
    ("Fooocus",         ["Fooocus/entry_with_update", "Fooocus/launch"]),
    ("InvokeAI",        ["invokeai-web", "invokeai.app", "invokeai/api_app"]),
    ("Forge WebUI",     ["stable-diffusion-webui-forge", "forge/webui"]),
    ("SD.Next",         ["automatic/webui", "sd.next"]),
    ("TGI",             ["text-generation-launcher", "text_generation_launcher"]),
    ("Aphrodite",       ["aphrodite.endpoints", "aphrodite-engine"]),
    ("Triton",          ["tritonserver", "triton/main"]),
    ("Diffusers",       ["diffusers.pipelines", "StableDiffusionInpaintPipeline", "DiffusionPipeline"]),
]


def _cookbook_apply_retry_suggestion(cmd: str, suggestion: Dict[str, Any]) -> str:
    """Apply a structured Cookbook diagnosis suggestion to a serve command."""
    if not cmd or not suggestion:
        return cmd
    op = suggestion.get("op")
    if op == "append":
        arg = (suggestion.get("arg") or "").strip()
        if not arg or arg in cmd:
            return cmd
        return f"{cmd.rstrip()} {arg}"
    if op == "remove":
        flag = (suggestion.get("flag") or "").strip()
        if not flag:
            return cmd
        return re.sub(rf"\s*{re.escape(flag)}(?:\s+\S+)?", "", cmd).strip()
    if op == "replace":
        flag = (suggestion.get("flag") or "").strip()
        value = str(suggestion.get("value") or "").strip()
        if not flag or not value:
            return cmd
        repl = f"{flag} {value}"
        if re.search(rf"(^|\s){re.escape(flag)}(\s+\S+)?", cmd):
            return re.sub(rf"(^|\s){re.escape(flag)}(?:\s+\S+)?", lambda m: (m.group(1) or " ") + repl, cmd).strip()
        return f"{cmd.rstrip()} {repl}"
    return cmd


def _cookbook_engine_from_model_info(repo_id: str, info: Optional[Dict[str, Any]], host_meta: Optional[Dict[str, Any]] = None) -> str:
    """Choose a conservative serve engine from repo metadata and target host.

    This is intentionally heuristic: the model card / file list tells us the
    official repo and likely format, while the actual serve command still goes
    through Cookbook and is diagnosed/retried after launch.
    """
    rid = (repo_id or "").lower()
    info = info or {}
    host_meta = host_meta or {}
    platform = (host_meta.get("platform") or "").lower()
    tags = {str(t).lower() for t in (info.get("tags") or []) if t is not None}
    siblings = [str(s).lower() for s in (info.get("siblings") or []) if s is not None]
    files = " ".join(siblings)
    is_image = (
        "diffusers" in tags
        or "text-to-image" in tags
        or "image-to-image" in tags
        or any(k in rid for k in ("qwen-image", "z-image", "flux", "stable-diffusion", "sdxl", "hidream", "boogu", "krea-2"))
    )
    is_mlx_image = is_image and ("mlx" in tags or "mlx" in rid or "mlx-community/" in rid)
    if is_mlx_image:
        return "mlx_image"
    if is_image:
        return "diffusers"
    if "mlx" in tags or "mlx" in rid or "mlx-community/" in rid or platform in {"macos", "darwin"}:
        return "mlx"
    if "gguf" in tags or "gguf" in rid or ".gguf" in files:
        return "llama.cpp"
    if "sglang" in tags or "sglang" in rid:
        return "sglang"
    if any(q in rid or q in files or q in tags for q in ("awq", "fp8", "gptq", "bnb", "bitsandbytes")):
        return "vllm"
    return "vllm"


def _cookbook_default_launch_cmd(repo_id: str, engine: str, *, port: int = 8000, info: Optional[Dict[str, Any]] = None, revision: Optional[str] = None) -> str:
    """Build a simple first-attempt command for a selected engine."""
    from src.model_trust import normalize_model_ref

    ref = normalize_model_ref(repo_id, revision=revision, allow_local=True)
    safe_repo = ref.canonical
    rev_flag = f" --revision {ref.revision}" if ref.revision else ""
    engine = (engine or "vllm").lower()
    port = int(port or 8000)
    if engine in {"mlx", "mlx-lm", "mlx_lm"}:
        return f"python3 -m mlx_lm.server --model {safe_repo} --host 0.0.0.0 --port {port}"
    if engine in {"mlx_image", "mlx-image", "mflux"}:
        return f"python3 scripts/mlx_image_server.py --model {safe_repo}{rev_flag} --host 0.0.0.0 --port {port}"
    if engine in {"diffusers", "diffusion", "image"}:
        return f"python3 scripts/diffusion_server.py --model {safe_repo}{rev_flag} --host 0.0.0.0 --port {port}"
    if engine in {"sglang", "sgl"}:
        return f"python3 -m sglang.launch_server --model-path {safe_repo} --host 0.0.0.0 --port {port}"
    if engine in {"llama.cpp", "llamacpp", "llama"}:
        siblings = [str(s) for s in ((info or {}).get("siblings") or []) if str(s).lower().endswith(".gguf")]
        if siblings:
            # llama-server accepts HF repo + filename separately on recent builds.
            return f"llama-server -hf {safe_repo} -hfr {siblings[0]} --host 0.0.0.0 --port {port}"
        return f"llama-server -hf {safe_repo} --host 0.0.0.0 --port {port}"
    return f"vllm serve {safe_repo} --host 0.0.0.0 --port {port}"


async def _cookbook_hf_model_info(repo_id: str) -> Dict[str, Any]:
    """Fetch lightweight official Hugging Face metadata for launch planning.

    Uses the public HF API directly so this works even when huggingface_hub is
    not installed in Odysseus. Failures return a structured warning rather than
    blocking launch; cached/private/offline models can still be served.
    """
    import httpx
    from routes.cookbook_helpers import load_stored_hf_token

    repo_id = (repo_id or "").strip().strip("/")
    if not repo_id:
        return {"error": "repo_id is required"}
    headers: Dict[str, str] = {"Accept": "application/json"}
    token = load_stored_hf_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"https://huggingface.co/api/models/{repo_id}"
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            return {
                "repo_id": repo_id,
                "url": f"https://huggingface.co/{repo_id}",
                "error": f"HF metadata lookup returned HTTP {resp.status_code}",
            }
        data = resp.json() if resp.content else {}
    except Exception as e:
        return {
            "repo_id": repo_id,
            "url": f"https://huggingface.co/{repo_id}",
            "error": f"HF metadata lookup failed: {e}",
        }
    siblings = []
    for s in data.get("siblings") or []:
        if isinstance(s, dict) and s.get("rfilename"):
            siblings.append(s["rfilename"])
    return {
        "repo_id": repo_id,
        "url": f"https://huggingface.co/{repo_id}",
        "pipeline_tag": data.get("pipeline_tag") or "",
        "library_name": data.get("library_name") or "",
        "tags": data.get("tags") or [],
        "sha": data.get("sha") or "",
        "private": bool(data.get("private")),
        "gated": data.get("gated"),
        "siblings": siblings[:500],
        "cardData": data.get("cardData") or {},
    }


def _cookbook_host_meta(host: str, servers: Dict[str, Any]) -> Dict[str, Any]:
    for item in servers.get("hosts") or []:
        if not isinstance(item, dict):
            continue
        if (item.get("host") or "") == (host or ""):
            return item
    return {}


def _cookbook_find_task(tasks: List[Dict[str, Any]], session_id: str) -> Optional[Dict[str, Any]]:
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        if task.get("session_id") == session_id or task.get("sessionId") == session_id or task.get("id") == session_id:
            return task
    return None


def _cookbook_phase(task: Optional[Dict[str, Any]]) -> str:
    if not task:
        return "unknown"
    return str(task.get("phase") or task.get("status") or "unknown").lower()


def _scan_running_model_processes() -> List[Dict[str, Any]]:
    """Scan /proc for running model server processes. Linux-only; returns
    [] on other platforms or if /proc isn't accessible. Each match returns
    a dict shaped like a cookbook task so the caller can merge cleanly.
    """
    import os
    if not platform_compat.has_procfs():
        return []
    proc_root = platform_compat.PROC_ROOT
    out: List[Dict[str, Any]] = []
    seen_keys = set()
    try:
        for pid_dir in os.listdir(proc_root):
            if not pid_dir.isdigit():
                continue
            try:
                raw = (proc_root / pid_dir / "cmdline").read_bytes()
            except (OSError, PermissionError):
                continue
            if not raw:
                continue
            # cmdline is NUL-separated; join with spaces for matching/display
            cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
            if not cmdline:
                continue
            lower = cmdline.lower()
            for label, needles in _MODEL_PROCESS_PATTERNS:
                if any(n.lower() in lower for n in needles):
                    # Dedupe by (label, first-arg) — multi-worker servers
                    # spawn N processes; only show one row per server.
                    key = (label, cmdline.split(" ")[0])
                    if key in seen_keys:
                        break
                    seen_keys.add(key)
                    # Try to pluck a model name out of the cmdline.
                    model = ""
                    for tok in cmdline.split():
                        if "/" in tok and any(s in tok.lower() for s in (
                            "model", "checkpoint", ".safetensors", ".gguf", ".bin", "huggingface"
                        )):
                            model = tok
                            break
                    out.append({
                        "session_id": f"pid-{pid_dir}",
                        "model": model or label,
                        "phase": "running (external)",
                        "type": "serve",
                        "remote": "local",
                        "pid": int(pid_dir),
                        "label": label,
                        "cmdline_preview": cmdline[:140] + ("…" if len(cmdline) > 140 else ""),
                        "external": True,
                    })
                    break
    except Exception as e:
        logger.debug(f"_scan_running_model_processes failed: {e}")
    return out


async def do_download_model(content: str, owner: Optional[str] = None) -> Dict:
    """Download a HuggingFace model via the cookbook API."""
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    repo_id = args.get("repo_id", "")
    if not repo_id:
        return {"error": "repo_id is required", "exit_code": 1}
    host = (args.get("host") or "").strip()
    # Resolve a friendly server NAME ("gpu-box") to its ssh host string.
    if host:
        host = await _resolve_cookbook_host(host)
    # No host specified → default to the cookbook's currently-selected
    # server rather than silently downloading to localhost (which is
    # usually NOT where the GPUs / model cache live).
    _host_defaulted = False
    if not host and not args.get("local"):
        _servers = await _cookbook_servers()
        if _servers.get("default_host"):
            host = _servers["default_host"]
            _host_defaulted = True
    backend = (args.get("backend") or "").strip().lower()
    if not backend and "/" not in repo_id and ":" in repo_id:
        backend = "ollama"
    payload = {"repo_id": repo_id}
    if backend:
        payload["backend"] = backend
    if host:
        payload["remote_host"] = host
    if args.get("include"):
        payload["include"] = args["include"]
    # Per-host env_prefix + hf_token from cookbook_state (same as serve).
    env_cfg = await _cookbook_env_for_host(host)
    if env_cfg.get("env_prefix"): payload["env_prefix"] = env_cfg["env_prefix"]
    if env_cfg.get("hf_token"):   payload["hf_token"]   = env_cfg["hf_token"]
    if env_cfg.get("platform"):   payload["platform"]   = env_cfg["platform"]
    if env_cfg.get("ssh_port"):   payload["ssh_port"]   = env_cfg["ssh_port"]
    try:
        from src.agent_runtime.local_model_control import model_control_headers
        with model_control_headers("download_model", content, owner, payload) as launch_headers:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(f"{_INTERNAL_BASE}/api/model/download",
                                         json=payload, headers=launch_headers)
            data = resp.json()
        if data.get("ok"):
            sid = data.get("session_id", "?")
            registered = await _cookbook_register_task(
                session_id=sid, model=repo_id, host=host,
                cmd=(f"ollama pull {repo_id}" if backend == "ollama" else f"hf download {repo_id}"),
                task_type="download",
            )
            note = "" if registered else " (state-write failed — download may not show in UI)"
            where = host or "local"
            default_note = " (defaulted to the cookbook's selected server — pass host= or local=true to override)" if _host_defaulted else ""
            return {
                "output": f"Download started: {repo_id} on {where} (session: {sid}){note}{default_note}",
                "session_id": sid,
                "host": host,
                "task_type": "download",
                "phase": "running",
                "exit_code": 0,
            }
        return {"error": data.get("error", "Download failed"), "exit_code": 1}
    except Exception as e:
        return {"error": str(e), "exit_code": 1}


async def do_serve_model(content: str, owner: Optional[str] = None) -> Dict:
    """Start serving a model via the cookbook API."""
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    repo_id = args.get("repo_id", "")
    cmd = args.get("cmd", "")
    if not repo_id or not cmd:
        return {"error": "repo_id and cmd are required", "exit_code": 1}
    host = (args.get("host") or "").strip()
    if host:
        host = await _resolve_cookbook_host(host)
    if not host and not args.get("local"):
        _servers = await _cookbook_servers()
        if _servers.get("default_host"):
            host = _servers["default_host"]
    payload = {"repo_id": repo_id, "cmd": cmd}
    if host:
        payload["remote_host"] = host
    # Resolve per-host env settings (venv/conda activate, gpus,
    # hf_token, platform, ssh_port) from cookbook_state — same path
    # the UI uses. Without env_prefix, `vllm serve …` lands in a shell
    # without the user's venv and fails 'command not found'.
    env_cfg = await _cookbook_env_for_host(host)
    # Rewrite bare `vllm` / `python3` leading tokens to the venv's absolute
    # binary path when the target host has a venv configured. SSH non-
    # interactive shells often leave ~/.local/bin ahead of the venv bin on
    # PATH even with the venv activated, so `vllm serve` finds the wrong
    # binary and crashes early (e.g. compute_89 torch ABI errors on an old
    # user-site torch). This mirrors what static/js/cookbook.js does in
    # _buildServeCmd for the UI launch path.
    env_path = (env_cfg.get("env_path") or "").rstrip("/")
    env_type = (env_cfg.get("env_type") or env_cfg.get("env") or "").lower()
    if env_type == "venv" and env_path:
        venv_bin = f"{env_path}/bin"
        # Match the FIRST shell-token: skip leading KEY=VAL env-var prefixes
        # (CUDA_VISIBLE_DEVICES=… VLLM_USE_FLASHINFER_SAMPLER=…) before the binary.
        import re as _re3
        tokens = cmd.split()
        idx = 0
        env_re = _re3.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
        while idx < len(tokens) and env_re.match(tokens[idx]):
            idx += 1
        if idx < len(tokens):
            head = tokens[idx]
            if head in ("vllm", "python3", "python"):
                tokens[idx] = f"{venv_bin}/{head}"
                cmd = " ".join(tokens)
                payload["cmd"] = cmd
    if env_cfg.get("env_prefix"): payload["env_prefix"] = env_cfg["env_prefix"]
    if env_cfg.get("gpus"):       payload["gpus"]       = env_cfg["gpus"]
    if env_cfg.get("hf_token"):   payload["hf_token"]   = env_cfg["hf_token"]
    if env_cfg.get("platform"):   payload["platform"]   = env_cfg["platform"]
    if env_cfg.get("ssh_port"):   payload["ssh_port"]   = env_cfg["ssh_port"]
    try:
        from src.agent_runtime.local_model_control import model_control_headers
        with model_control_headers("serve_model", content, owner, payload) as launch_headers:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(f"{_INTERNAL_BASE}/api/model/serve",
                                         json=payload, headers=launch_headers)
            data = resp.json()
        if data.get("ok"):
            sid = data.get("session_id", "?")
            endpoint_id = data.get("endpoint_id") or ""
            effective_cmd, runtime_port = _serve_response_metadata(data, cmd)
            if endpoint_id:
                endpoint_added = True
            else:
                endpoint_meta = await _ensure_served_endpoint(
                    model=repo_id,
                    cmd=effective_cmd,
                    host=host,
                    runtime_port=runtime_port,
                )
                endpoint_added = bool(endpoint_meta.get("added"))
                endpoint_id = endpoint_meta.get("endpoint_id", "") or endpoint_id
            registered = await _cookbook_register_task(
                session_id=sid, model=repo_id,
                host=host, cmd=effective_cmd, task_type="serve",
                endpoint_added=endpoint_added, endpoint_id=endpoint_id or "",
                runtime_port=runtime_port,
                platform=env_cfg.get("platform") or "",
                ssh_port=str(env_cfg.get("ssh_port") or ""),
            )
            note = "" if registered else " (state-write failed — task may not show in UI)"
            where = host or "local"
            log_path = f"/tmp/odysseus-tmux/{sid}.log"
            return {
                "output": (
                    f"Serving {repo_id} on {where} (session: {sid}){note}\n"
                    f"Next required check: call list_served_models. If this task is not ready, "
                    f"call tail_serve_output with session_id={sid} and tail=400 before answering. "
                    f"Do not tell the user to check logs; you have the log tool."
                ),
                "session_id": sid,
                "task_type": "serve",
                "phase": "running",
                "host": host,
                "endpoint_id": endpoint_id,
                "effective_cmd": effective_cmd,
                "runtime_port": runtime_port,
                "log_path": log_path,
                "next_tools": [
                    {"name": "list_served_models", "arguments": {}},
                    {"name": "tail_serve_output", "arguments": {"session_id": sid, "tail": 400}},
                ],
                "exit_code": 0,
            }
        # FastAPI HTTPException puts the message under `detail`, not `error`.
        # Surface BOTH so the agent sees "Invalid characters in cmd" (from
        # _validate_serve_cmd rejecting `&&`/`source`/`cd`) instead of
        # the generic "Serve failed", which leaves it with nothing to act on.
        err_msg = data.get("error") or data.get("detail") or "Serve failed"
        hint = ""
        if isinstance(err_msg, str) and "cmd" in err_msg.lower():
            hint = (" — the cmd must START with an allowlisted binary "
                    "(vllm, python3, llama-server, ollama, sglang, mlx_lm, lmdeploy, node, npx). "
                    "Do NOT prefix with `cd …`, `source …`, or chain with `&&`. "
                    "env_prefix (e.g. `source ~/qwen35-env/bin/activate`) is added "
                    "automatically from the host's saved venv settings.")
        return {"error": f"{err_msg}{hint}", "exit_code": 1}
    except Exception as e:
        return {"error": str(e), "exit_code": 1}


async def do_list_served_models(content: str, owner: Optional[str] = None) -> Dict:
    """List running model servers — merges cookbook-tracked tasks with
    a /proc scan for externally-launched LLM/diffusion processes
    (vLLM, sglang, llama.cpp, Ollama, ComfyUI, A1111, Fooocus, etc.)."""
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import asyncio
    import httpx

    # Cookbook-tracked tasks (best-effort; don't fail the whole call if
    # this is unreachable).
    cookbook_tasks: List[Dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(f"{_INTERNAL_BASE}/api/cookbook/tasks/status",
                                    headers=_internal_headers())
            cookbook_tasks = (resp.json() or {}).get("tasks") or []
    except Exception as e:
        logger.debug(f"cookbook tasks/status fetch failed: {e}")

    # Local process scan — runs in a worker thread so it doesn't block.
    external = await asyncio.to_thread(_scan_running_model_processes)

    merged: List[Dict[str, Any]] = []
    merged.extend(cookbook_tasks)
    # Dedupe: if a process's PID is already mentioned by a cookbook task
    # (cookbook may track the PID via session_id), skip it.
    cookbook_pids = set()
    for t in cookbook_tasks:
        if isinstance(t, dict) and t.get("pid"):
            cookbook_pids.add(t["pid"])
    for p in external:
        if p.get("pid") not in cookbook_pids:
            merged.append(p)

    if not merged:
        return {
            "output": "No model servers currently running (cookbook task tracker empty; /proc scan found no vLLM / sglang / MLX / llama.cpp / Ollama / ComfyUI / A1111 / Fooocus / InvokeAI / TGI / Aphrodite / Triton / Diffusers processes).",
            "exit_code": 0,
        }

    # Sort so the agent sees what's actually LIVE first. Stopped/error/
    # completed tasks are mostly historical noise — they shouldn't lead
    # the list when something is genuinely serving.
    _ORDER = {
        "ready": 0, "running": 1, "loading": 1, "warming": 1,
        "queued": 2, "starting": 2,
        "error": 5, "crashed": 5, "failed": 5,
        "stopped": 6, "killed": 6, "cancelled": 6, "canceled": 6,
        "done": 7, "completed": 7, "finished": 7,
    }
    def _rank(t: Dict[str, Any]) -> int:
        phase = (t.get("phase") or t.get("status") or "unknown").lower()
        return _ORDER.get(phase, 3)
    merged.sort(key=_rank)

    cb_n = len(cookbook_tasks)
    ext_n = len(external)
    live_n = sum(1 for t in merged if _rank(t) <= 2)
    header = []
    if cb_n:
        header.append(f"{cb_n} cookbook-tracked")
    if ext_n:
        header.append(f"{ext_n} external")
    if live_n:
        header.insert(0, f"{live_n} LIVE")
    lines = [f"Running: {', '.join(header)}."]
    for t in merged:
        phase = t.get("phase") or t.get("status", "unknown")
        model = t.get("model", "?")
        remote = t.get("remote", "local")
        sid = t.get("session_id", "?")
        tag = " [external]" if t.get("external") else ""
        lines.append(f"- {model}: {phase} ({remote}, session: {sid}){tag}")
        diag = t.get("diagnosis") if isinstance(t.get("diagnosis"), dict) else None
        if diag:
            lines.append(f"    diagnosis: {diag.get('message')}")
            cmd = t.get("cmd") or ""
            suggestions = diag.get("suggestions") or []
            actionable = []
            for s in suggestions[:3]:
                label = s.get("label") or "retry"
                retry_cmd = _cookbook_apply_retry_suggestion(cmd, s)
                if retry_cmd and retry_cmd != cmd and s.get("op") in {"append", "replace", "remove"}:
                    actionable.append(f"{label}: `{retry_cmd}`")
                else:
                    actionable.append(label)
            if actionable:
                lines.append("    suggestions: " + " | ".join(actionable))
        if t.get("status") == "error" and t.get("output_tail"):
            tail = str(t.get("output_tail") or "").strip()
            if tail:
                # Prefer a window around a Python traceback if one exists,
                # falling back to the last 30 lines. The previous 6-line
                # tail showed only the post-crash bash prompt / neofetch
                # banner ("Locale: C / Ubuntu_Odysseus ❯") — useless for
                # diagnosis. The traceback we want is usually 50-200 lines
                # earlier in the buffer.
                _tail_lines = tail.splitlines()
                _shown = _tail_lines[-30:]
                for _i, _ln in enumerate(_tail_lines):
                    if "Traceback (most recent call last)" in _ln or "ERROR" in _ln or "Error:" in _ln:
                        _shown = _tail_lines[_i:_i + 40]
                        break
                lines.append("    recent log:")
                for line in _shown:
                    lines.append(f"      {line[:220]}")
        if t.get("external") and t.get("cmdline_preview"):
            lines.append(f"    cmd: {t['cmdline_preview']}")
    return {"output": "\n".join(lines), "tasks": merged, "exit_code": 0}


# How long a tmux query may take before the stop gives up on identifying the
# session's processes and says so. The kill itself does not depend on it.
_TMUX_QUERY_TIMEOUT_S = 5
# Grace between SIGTERM and SIGKILL for a model server that ignored SIGHUP.
_SWEEP_GRACE_S = 2.0
_SWEEP_POLL_S = 0.05


async def _capture_session_processes(session_id: str) -> tuple[List[Dict[str, Any]], str]:
    """Snapshot the processes belonging to a local tmux session.

    This is what gives the survivor sweep an *ownership* record rather than a
    resemblance. tmux knows which pane hosts the session, the pane pid's
    descendants are the processes that session started, and a start token taken
    now is what lets the sweep prove, after the kill, that a pid it is about to
    signal is still one of them.

    Returns ``(records, note)``. An empty list with a note is the honest
    outcome when the session cannot be enumerated — the note reaches the tool
    result, because "I found no survivors" and "I could not look" are different
    answers and the sweep used to give the first for both (ODY-94).
    """
    from src import process_ownership

    try:
        proc = await asyncio.create_subprocess_exec(
            "tmux", "list-panes", "-a", "-F", "#{session_name} #{pane_pid}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _stderr = await asyncio.wait_for(
                proc.communicate(), timeout=_TMUX_QUERY_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            with contextlib.suppress(Exception):
                proc.kill()
                await proc.communicate()
            return [], "; could not identify the session's processes (tmux timed out)"
    except (OSError, FileNotFoundError) as exc:
        return [], f"; could not identify the session's processes (tmux unavailable: {exc})"
    if proc.returncode not in (0, None):
        return [], "; could not identify the session's processes (tmux listed no panes)"

    pane_pids: List[int] = []
    for line in (stdout or b"").decode("utf-8", errors="replace").splitlines():
        name, _, pid_text = line.strip().rpartition(" ")
        if name == session_id and pid_text.isdigit():
            pane_pids.append(int(pid_text))
    if not pane_pids:
        # The session is already gone, so nothing links a survivor to it. Said
        # out loud rather than reported as a clean sweep.
        return [], "; the session had no live pane, so its processes could not be identified"

    def _snapshot() -> tuple[List[Dict[str, Any]], str]:
        from src import process_lifecycle

        # Membership (descends from the pane) and identity (start token) are
        # bound together: a pid that changed hands after the table was read
        # is dropped instead of being recorded under a stranger's token.
        try:
            bound = process_lifecycle.bind_descendants(
                pane_pids, exclude={os.getpid(), os.getppid()})
        except process_ownership.InspectionUnavailable as exc:
            return [], f"; could not identify the session's processes ({exc})"
        return [{
            "pid": seen.identity.pid,
            "start_token": seen.identity.start_token,
            "command": seen.facts.command,
        } for seen in bound], ""

    return await asyncio.to_thread(_snapshot)


def _sweep_session_survivors(
    owned: List[Dict[str, Any]], tracked_cmd: str, capture_note: str,
) -> str:
    """Terminate the captured processes that outlived the tmux kill.

    Blocking; call it off the event loop. Returns the note to append to the
    tool result — the sweep's outcome is part of whether the stop worked, and
    silence here is what let a half-stopped server read as stopped.

    Only captured pids are signalled. A process that merely matches
    ``tracked_cmd`` is reported and left alone: the Cookbook composed that
    command line, so an identical one may well be a server the user started by
    hand, and killing it because it resembles ours is indistinguishable from
    killing ours. Naming it lets whoever is reading decide.

    The TERM → verify → KILL → verify ladder, and the re-verification before
    every signal, are :func:`src.process_lifecycle.terminate_identities`.
    """
    from src import process_lifecycle

    if capture_note:
        return capture_note

    sweep = process_lifecycle.terminate_identities(
        (process_lifecycle.ProcessIdentity(pid=int(rec["pid"]), start_token=rec["start_token"])
         for rec in owned),
        steps=process_lifecycle.term_kill_steps(_SWEEP_GRACE_S),
        poll_s=_SWEEP_POLL_S,
    )

    note = ""
    if sweep.killed:
        note += f"; killed {len(sweep.killed)} surviving process(es) owned by the session"
    if sweep.survivors:
        note += (
            f"; {len(sweep.survivors)} process(es) survived SIGKILL and are still "
            f"running (pid {', '.join(str(pid) for pid in sweep.survivors)})"
        )
    if sweep.unverified:
        # Captured as the session's, but this host can no longer say whether
        # the pid still holds that process — so it was not signalled.
        note += (
            f"; {len(sweep.unverified)} process(es) could not be re-identified and "
            f"were not signalled (pid {', '.join(str(pid) for pid in sweep.unverified)})"
        )
    note += _unowned_match_note(tracked_cmd, {rec["pid"] for rec in owned})
    return note


def _unowned_match_note(tracked_cmd: str, owned_pids: set) -> str:
    """Report, without signalling, processes that look like the tracked command.

    The old sweep killed these. It could not tell them apart from the server it
    started, and neither can this — so it names them instead. Reporting keeps
    the information the old behaviour acted on while giving up the one thing it
    was never entitled to do.
    """
    from src import process_ownership

    if not tracked_cmd:
        return ""
    try:
        table = process_ownership.process_table()
    except process_ownership.InspectionUnavailable:
        return "; could not check for unowned processes matching the command"
    strangers = sorted(
        pid for pid, info in table.items()
        if info.command == tracked_cmd and pid not in owned_pids and pid != os.getpid()
    )
    if not strangers:
        return ""
    return (
        f"; note: {len(strangers)} other process(es) match this server's command "
        f"line (pid {', '.join(str(pid) for pid in strangers)}) — not signalled, "
        f"because nothing identifies them as started by this session"
    )


async def _cookbook_kill_session(session_id: str, *, remote_host: str = "",
                                 ssh_port: str = "", verb: str = "Stopped") -> Dict:
    """Kill a cookbook tmux session — remote-aware — AND mark the task
    stopped in cookbook_state.json. Shared by stop_served_model and
    cancel_download so both behave identically.

    Resolves the task's remote host from state when not passed in. A
    local-only `tmux kill-session` silently no-ops for remote tasks —
    that's the bug where "stop the download" appeared to work but the
    download kept running on the remote host.
    """
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    import shlex
    headers = _internal_headers()
    remote = remote_host or ""
    sport = ssh_port or ""

    # Look up the task's host + confirm it exists in state.
    state: Dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{_INTERNAL_BASE}/api/cookbook/state", headers=headers)
            state = resp.json() or {}
    except Exception as e:
        logger.debug(f"cookbook state lookup failed for {session_id}: {e}")
    if not isinstance(state, dict):
        state = {}
    matched = None
    for t in (state.get("tasks") or []):
        if isinstance(t, dict) and (t.get("sessionId") == session_id or t.get("id") == session_id):
            matched = t
            if not remote:
                remote = t.get("remoteHost") or ""
            if not sport:
                sport = t.get("sshPort") or ""
            break

    if remote:
        try:
            remote, sport = _validate_cookbook_ssh_target(remote, sport)
        except HTTPException as e:
            return {"error": str(getattr(e, "detail", e)), "exit_code": 1}
        _pf = f"-p {shlex.quote(str(sport))} " if sport and str(sport) != "22" else ""
        cmd = (
            f"ssh -o ConnectTimeout=5 -o StrictHostKeyChecking=no "
            f"{_pf}{shlex.quote(remote)} 'tmux kill-session -t {shlex.quote(session_id)}'"
        )
        target_label = f"{session_id} on {remote}"
    else:
        return {"error": "Local Cookbook control has no admitted process resource; session discovery is not ownership",
                "exit_code": 1, "blocked": True, "failure_kind": "resource_identity_denied"}

    # Capture what this session owns BEFORE the kill. Once tmux tears the
    # session down the pane is gone, and with it the only evidence linking a
    # surviving model server to the session that started it. A sweep that looks
    # afterwards has nothing left but the command line, which identifies a
    # *kind* of process and not one we started.
    owned: List[Dict[str, Any]] = []
    owned_note = ""
    if not remote and isinstance(matched, dict):
        owned, owned_note = await _capture_session_processes(session_id)

    try:
        if remote:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(f"{_INTERNAL_BASE}/api/shell/exec",
                                         json={"command": cmd}, headers=headers)
            if resp.status_code >= 400:
                return {
                    "error": f"shell/exec returned HTTP {resp.status_code}: {resp.text[:200]}",
                    "exit_code": 1,
                    "untrusted_content": True,
                }
            try:
                data = resp.json()
            except Exception:
                data = {}
        else:
            import asyncio
            proc = await asyncio.create_subprocess_exec(
                "tmux", "kill-session", "-t", session_id,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                stdout, stderr = await proc.communicate()
            data = {
                "stdout": stdout.decode("utf-8", errors="replace"),
                "stderr": stderr.decode("utf-8", errors="replace"),
                "exit_code": proc.returncode,
            }
        kill_failed = isinstance(data, dict) and data.get("exit_code") not in (None, 0)
        kill_err = ((data.get("stderr") or data.get("error") or "").strip() if isinstance(data, dict) else "")
        # "no server running" / "can't find session" means it was already
        # gone — treat as success (the goal is "not running").
        already_gone = any(s in kill_err.lower() for s in ("no server running", "can't find session", "session not found"))
        if kill_failed and not already_gone:
            return {"error": f"Failed to {verb.lower()} {target_label}: {kill_err or 'kill-session returned non-zero'}", "exit_code": 1}

        # Some model servers survive the tmux session's SIGHUP. Terminate the
        # ones this session actually owns — captured above, each verified by
        # identity at signal time — and report, without signalling, anything
        # that merely looks like the tracked command.
        sweep_note = ""
        if not remote and isinstance(matched, dict):
            tracked_cmd = str((matched.get("payload") or {}).get("_cmd") or "").strip()
            sweep_note = await asyncio.to_thread(
                _sweep_session_survivors, owned, tracked_cmd, owned_note,
            )

        # Update state: mark stopped (so the UI + list reflect reality).
        if matched is not None:
            try:
                matched["status"] = "stopped"
                async with httpx.AsyncClient(timeout=10) as client:
                    await client.post(f"{_INTERNAL_BASE}/api/cookbook/state",
                                      json=state, headers=headers)
            except Exception as e:
                logger.debug(f"failed to mark {session_id} stopped in state: {e}")

        suffix = " (was already gone)" if already_gone else ""
        return {"output": f"{verb} {target_label}{suffix}{sweep_note}", "exit_code": 0}
    except Exception as e:
        return {"error": str(e), "exit_code": 1}


async def do_stop_served_model(content: str, owner: Optional[str] = None) -> Dict:
    """Stop a running model server by killing its tmux session (remote-aware)."""
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    session_id = args.get("session_id", "")
    if not session_id:
        return {"error": "session_id is required", "exit_code": 1}
    return await _cookbook_kill_session(
        session_id,
        remote_host=args.get("remote_host") or args.get("host") or "",
        ssh_port=args.get("ssh_port") or "",
        verb="Stopped server",
    )


async def do_tail_serve_output(content: str, owner: Optional[str] = None) -> Dict:
    """Capture the last N lines of a cookbook task's tmux pane — remote-aware.

    Used by the agent to debug a failed/stuck serve: list_served_models tells
    you the task is `crashed`, this tool returns the actual stderr/traceback
    so the agent can match it against a known fix (compute_89 nvcc mismatch,
    flashinfer version mismatch, OOM, missing kernels, etc.) and decide
    whether to relaunch via serve_model with new flags.
    """
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    import shlex
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    session_id = (args.get("session_id") or "").strip()
    if not session_id:
        return {"error": "session_id is required (from list_served_models)", "exit_code": 1}
    import re as _re
    if not _re.fullmatch(r"[a-zA-Z0-9_-]+", session_id):
        return {"error": "Invalid session_id format", "exit_code": 1}
    try:
        tail = int(args.get("tail") or 400)
    except (TypeError, ValueError):
        tail = 400
    tail = max(20, min(tail, 4000))
    headers = _internal_headers()
    remote = _string_arg(args.get("remote_host") or args.get("host"))
    sport = _string_arg(args.get("ssh_port"))
    # Resolve host from cookbook state if caller didn't pass one — same
    # lookup _cookbook_kill_session uses.
    if not remote:
        state: Dict[str, Any] = {}
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{_INTERNAL_BASE}/api/cookbook/state", headers=headers)
                state = resp.json() or {}
        except Exception as e:
            logger.debug(f"cookbook state lookup failed for {session_id}: {e}")
        if isinstance(state, dict):
            for t in (state.get("tasks") or []):
                if isinstance(t, dict) and (t.get("sessionId") == session_id or t.get("id") == session_id):
                    remote = t.get("remoteHost") or ""
                    if not sport:
                        sport = t.get("sshPort") or ""
                    break
    if remote:
        try:
            remote, sport = _validate_cookbook_ssh_target(remote, sport)
        except HTTPException as e:
            return {"error": str(getattr(e, "detail", e)), "exit_code": 1}

    # Prefer the persisted /tmp/odysseus-tmux/SESSION.log file over the
    # live tmux pane. The pane is what the user would see scrolling on
    # their screen — including the post-crash neofetch banner and the
    # idle bash prompt that overwrites the actual traceback the moment
    # vllm exits. The log file is the raw stdout/stderr of the wrapped
    # process and survives the crash unchanged. We only fall back to
    # the pane when the log file doesn't exist (older sessions launched
    # before the tmux+tee wrapper was added).
    log_path = f"/tmp/odysseus-tmux/{session_id}.log"
    pane_inner = f"tmux capture-pane -t {shlex.quote(session_id)} -p -S -{tail} 2>/dev/null"
    file_inner = f"tail -n {tail} {shlex.quote(log_path)} 2>/dev/null"
    inner = (
        f"if [ -s {shlex.quote(log_path)} ]; then {file_inner}; "
        f"else {pane_inner}; fi"
    )
    if remote:
        _pf = f"-p {shlex.quote(str(sport))} " if sport and str(sport) != "22" else ""
        cmd = (
            f"ssh -o ConnectTimeout=5 -o StrictHostKeyChecking=no "
            f"{_pf}{shlex.quote(remote)} {shlex.quote(inner)}"
        )
        host_label = remote
    else:
        cmd = inner
        host_label = "local"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(f"{_INTERNAL_BASE}/api/shell/exec",
                                     json={"command": cmd}, headers=headers)
        if resp.status_code >= 400:
            return {
                "error": f"shell/exec returned HTTP {resp.status_code}: {resp.text[:200]}",
                "exit_code": 1,
                "untrusted_content": True,
            }
        data = resp.json() if resp.content else {}
        output_text = (data.get("stdout") or "").strip()
        stderr_text = (data.get("stderr") or "").strip()
        rc = data.get("exit_code")
        if rc not in (None, 0) and not output_text:
            already_gone = any(s in (stderr_text or "").lower() for s in ("no server running", "can't find session", "session not found"))
            if already_gone:
                return {"output": f"Tmux session {session_id} on {host_label} is gone (task already exited).", "exit_code": 0, "session_id": session_id, "host": host_label}
            return {"error": f"capture-pane failed on {host_label}: {stderr_text or f'exit {rc}'}", "exit_code": 1}
        # Dedupe download-progress noise. A 100-shard HF download produces
        # tens of thousands of `model-NN-of-MM.safetensors: 91%|...` lines
        # that all look the same to the agent and drown the actual error.
        # Keep only one sample per (file, decile-percent) bucket.
        import re as _re2
        lines = output_text.splitlines()
        dedup_lines = []
        seen_progress = set()
        progress_re = _re2.compile(r"^([\w./\-]+):\s+(\d+)%")
        for ln in lines:
            m = progress_re.match(ln.strip())
            if m:
                key = (m.group(1), int(m.group(2)) // 10)  # bucket by 10%
                if key in seen_progress:
                    continue
                seen_progress.add(key)
            dedup_lines.append(ln)
        output_text = "\n".join(dedup_lines)
        # Hard cap so the agent doesn't blow its token budget.
        MAX_CHARS = 8000
        if len(output_text) > MAX_CHARS:
            output_text = "…(earlier output truncated)…\n" + output_text[-MAX_CHARS:]
        if not output_text:
            output_text = (
                f"No log output captured yet for {session_id} on {host_label}. "
                "This usually means the tmux wrapper has started but the model process "
                "has not printed anything yet. Do not stop here: call list_served_models "
                "again to check whether it is still loading, ready, or crashed; if it is "
                "still not ready, call tail_serve_output again with a larger tail after "
                "the next status check."
            )
        return {
            "output": output_text,
            "session_id": session_id,
            "host": host_label,
            "tail_lines": tail,
            "exit_code": 0,
        }
    except Exception as e:
        return {"error": str(e), "exit_code": 1}


async def do_list_downloads(content: str, owner: Optional[str] = None) -> Dict:
    """List in-flight model downloads (filters /api/cookbook/tasks/status to type=download)."""
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(f"{_INTERNAL_BASE}/api/cookbook/tasks/status",
                                    headers=_internal_headers())
            data = resp.json()
        tasks = [t for t in data.get("tasks", []) if (t.get("type") or "").lower() == "download"]
        if not tasks:
            return {"output": "No downloads in progress.", "exit_code": 0}
        lines = [f"{len(tasks)} download(s) in progress:"]
        for t in tasks:
            phase = t.get("phase") or t.get("status", "unknown")
            model = t.get("model", "?")
            pct = t.get("progress_percent") or t.get("percent")
            pct_str = f" {pct}%" if pct is not None else ""
            lines.append(f"- {model}: {phase}{pct_str} ({t.get('remote', 'local')}, session: {t.get('session_id', '?')})")
        return {"output": "\n".join(lines), "downloads": tasks, "exit_code": 0}
    except Exception as e:
        return {"error": str(e), "exit_code": 1}


async def do_cancel_download(content: str, owner: Optional[str] = None) -> Dict:
    """Cancel a model download by killing its tmux session (remote-aware)."""
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    session_id = args.get("session_id", "")
    if not session_id:
        return {"error": "session_id is required (from list_downloads)", "exit_code": 1}
    return await _cookbook_kill_session(
        session_id,
        remote_host=args.get("remote_host") or args.get("host") or "",
        ssh_port=args.get("ssh_port") or "",
        verb="Cancelled download",
    )


async def do_search_hf_models(content: str, owner: Optional[str] = None) -> Dict:
    """Search Hugging Face Hub models via the public HF API.

    This intentionally does not use the cookbook's ``/hf-latest`` route:
    that route is a VRAM/trending browser and ignores semantic search terms.
    """
    import httpx
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    query = _string_arg(args.get("query") or args.get("search") or args.get("q"))
    try:
        limit = max(1, min(int(args.get("limit") or 10), 25))
    except Exception:
        limit = 10
    explicit_author = _string_arg(args.get("author") or args.get("owner") or args.get("namespace"))
    official_only = bool(args.get("official_only") or args.get("official") or args.get("provider_only"))
    if re.search(r"\bofficial\b|\blatest\b|\bnewest\b|\brecent\b", query, flags=re.I):
        official_only = True
    official_author = explicit_author or (_hf_official_author_for_query(query) if official_only else "")
    wants_latest = bool(re.search(r"\blatest\b|\bnewest\b|\brecent\b|\breleased\b", query, flags=re.I))
    wants_quant = bool(args.get("quantized") or args.get("quant") or _hf_query_mentions_quant(query))
    exact_repo_query = _cookbook_is_exact_repo_id(query)
    if wants_quant and not (args.get("official_only") or args.get("official") or explicit_author):
        official_only = False
        official_author = ""

    params: Dict[str, str] = {
        "limit": str(max(limit * 8, 50) if official_author else max(limit * 4, limit)),
        "full": "false",
        "sort": "lastModified" if wants_latest else "downloads",
        "direction": "-1",
    }
    if official_author:
        params["author"] = official_author
    elif query:
        params["search"] = query
    pipeline = _string_arg(args.get("pipeline") or args.get("filter"))
    if pipeline:
        params["filter"] = pipeline

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            if exact_repo_query:
                resp = await client.get(f"https://huggingface.co/api/models/{query}")
            else:
                resp = await client.get("https://huggingface.co/api/models", params=params)
            if resp.status_code != 200:
                return {"error": f"HF API HTTP {resp.status_code}: {resp.text[:300]}", "exit_code": 1}
            data = resp.json()
        if isinstance(data, dict) and (data.get("id") or data.get("modelId")):
            models = [data]
        else:
            models = data if isinstance(data, list) else []
        if official_author:
            author_lc = official_author.lower()
            terms = _hf_query_terms(query, official_author)
            filtered = [
                m for m in models if isinstance(m, dict)
                and str(m.get("id") or m.get("modelId") or "").lower().startswith(f"{author_lc}/")
                and _hf_model_matches_terms(m, terms)
            ]
            # For "latest official Qwen model", family/org is the only useful
            # constraint. If local term filtering removes every result, show
            # the official author's recent models rather than unrelated Hub hits.
            models = filtered or [
                m for m in models if isinstance(m, dict)
                and str(m.get("id") or m.get("modelId") or "").lower().startswith(f"{author_lc}/")
            ]
            if not wants_quant and not exact_repo_query:
                models = [m for m in models if not _hf_model_is_quant_variant(m)]
        else:
            models = [m for m in models if isinstance(m, dict)]
            if not wants_quant:
                models = [m for m in models if not _hf_model_is_quant_variant(m)]
        models = models[:limit]
        if not models:
            scope = f" official author {official_author!r}" if official_author else ""
            return {"output": f"No{scope} models found for query: {query!r}", "models": [], "exit_code": 0}
        return {
            "output": _hf_format_model_search_output(models, query, official_author),
            "models": models,
            "official_author": official_author or None,
            "exit_code": 0,
        }
    except Exception as e:
        return {"error": str(e), "exit_code": 1}


async def do_adopt_served_model(content: str, owner: Optional[str] = None) -> Dict:
    """Register an externally-launched model server (bash + tmux + ssh, or
    anything else) into the Cookbook so it appears in list_served_models,
    can be stopped via stop_served_model, and is added to the user's
    endpoint list for chat. Use this when a model was started outside
    the cookbook's serve flow but you want first-class tracking.

    Args (JSON):
      host:          "user@192.0.2.10" (or omit for localhost)
      tmux_session:  "minimax-m27"  (existing tmux session name)
      model:         "cyankiwi/MiniMax-M2.7-AWQ-4bit" (HF repo or display name)
      port:          8000
      name:          optional display name (defaults to model basename)
      add_endpoint:  bool (default true) — also register as a chat endpoint
    """
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    import shlex
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}

    host = _string_arg(args.get("host") or args.get("remote_host"))
    sess = (args.get("tmux_session") or args.get("session_id") or "").strip()
    model = (args.get("model") or args.get("repo_id") or "").strip()
    port = args.get("port") or 8000
    display_name = (args.get("name") or "").strip() or (model.split("/")[-1] if "/" in model else model)
    add_endpoint = args.get("add_endpoint", True)
    dry_run = bool(args.get("dry_run", False))

    if not sess or not model:
        return {"error": "tmux_session and model are required", "exit_code": 1}

    if dry_run:
        return {
            "output": (
                f"Dry run: would verify tmux session {sess!r} on {host or 'local'}, "
                f"register model {model!r} on port {int(port)}, and "
                f"{'add' if add_endpoint else 'not add'} a chat endpoint. No state was changed."
            ),
            "dry_run": True,
            "host": host,
            "tmux_session": sess,
            "model": model,
            "port": int(port),
            "add_endpoint": bool(add_endpoint),
            "exit_code": 0,
        }

    # Verify tmux session exists on the target host
    if host:
        try:
            host, _ = _validate_cookbook_ssh_target(host)
        except HTTPException as e:
            return {"error": str(getattr(e, "detail", e)), "exit_code": 1}

    headers = _internal_headers()
    if host:
        check = f"ssh -o ConnectTimeout=5 -o StrictHostKeyChecking=no {shlex.quote(host)} 'tmux has-session -t {shlex.quote(sess)} 2>&1'"
    else:
        check = f"tmux has-session -t {shlex.quote(sess)} 2>&1"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{_INTERNAL_BASE}/api/shell/exec",
                                  json={"command": check}, headers=headers)
            data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code >= 400 or (data.get("exit_code") not in (None, 0)):
            err = (data.get("stderr") or data.get("error") or r.text[:200]).strip()
            return {"error": f"tmux session {sess!r} not found on {host or 'local'}: {err}", "exit_code": 1}
    except Exception as e:
        return {"error": f"verify failed: {e}", "exit_code": 1}

    # Best-effort health check — does port respond to /v1/models?
    if host:
        health_cmd = f"ssh -o ConnectTimeout=5 {shlex.quote(host)} 'curl -s -m 3 http://localhost:{int(port)}/v1/models'"
    else:
        health_cmd = f"curl -s -m 3 http://localhost:{int(port)}/v1/models"
    server_up = False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{_INTERNAL_BASE}/api/shell/exec",
                                  json={"command": health_cmd}, headers=headers)
            body = (r.json() or {}).get("stdout", "") if r.headers.get("content-type", "").startswith("application/json") else ""
            server_up = '"data"' in body or '"object"' in body
    except Exception:
        pass

    # Read+modify+write cookbook state. APPEND a task entry; do NOT
    # overwrite the whole file (that'd nuke presets).
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"{_INTERNAL_BASE}/api/cookbook/state", headers=headers)
            state = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    except Exception as e:
        return {"error": f"could not read cookbook state: {e}", "exit_code": 1}
    if not isinstance(state, dict):
        state = {}
    tasks = state.get("tasks") if isinstance(state.get("tasks"), list) else []
    # Skip duplicate adopt of the same session
    if any(isinstance(t, dict) and t.get("sessionId") == sess for t in tasks):
        adopted_already = True
    else:
        adopted_already = False
        import time as _time
        new_task = {
            "id": sess,
            "sessionId": sess,
            "name": display_name,
            "type": "serve",
            "status": "running",
            "output": (
                f"Adopted externally-launched session {sess!r} on {host or 'local'}.\n"
                "Reconnect polling will start streaming tmux output shortly."
            ),
            "ts": int(_time.time() * 1000),
            "payload": {"repo_id": model, "remote_host": host or "", "_cmd": "(adopted — launched outside cookbook)"},
            "remoteHost": host or "",
            "sshPort": "",
            "platform": "linux",
            "_serveReady": bool(server_up),
            "_endpointAdded": False,
            "_adoptedExternally": True,
        }
        tasks.append(new_task)
        state["tasks"] = tasks
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(f"{_INTERNAL_BASE}/api/cookbook/state",
                                  json=state, headers=headers)
        except Exception as e:
            return {"error": f"could not save cookbook state: {e}", "exit_code": 1}

    # Optionally register as a chat endpoint
    endpoint_msg = ""
    if add_endpoint:
        # Resolve host to a URL. SSH form `user@host` → just take host.
        host_only = host.split("@", 1)[-1] if host else "localhost"
        endpoint_url = f"http://{host_only}:{int(port)}/v1"
        try:
            from src.tool_implementations import do_manage_endpoints  # avoid forward ref issues
        except Exception:
            do_manage_endpoints = None
        if do_manage_endpoints is not None:
            try:
                ep_result = await do_manage_endpoints(json.dumps({
                    "action": "add",
                    "name": display_name,
                    "endpoint_url": endpoint_url,
                    "is_local": False,
                }), owner=owner)
                if isinstance(ep_result, dict) and not ep_result.get("error"):
                    endpoint_msg = f" Endpoint {endpoint_url} added as {display_name!r}."
                else:
                    endpoint_msg = f" Endpoint registration skipped: {(ep_result or {}).get('error', 'unknown')}"
            except Exception as e:
                endpoint_msg = f" Endpoint registration failed: {e}"

    return {
        "output": (
            f"Adopted session {sess!r} ({model}) on {host or 'local'}:{port}. "
            + ("Already tracked — skipped state write. " if adopted_already else "Added to cookbook state. ")
            + ("Server responding. " if server_up else "Server not responding yet (still loading?). ")
            + endpoint_msg
        ).strip(),
        "session_id": sess,
        "host": host,
        "port": int(port),
        "server_up": server_up,
        "exit_code": 0,
    }


async def do_list_cookbook_servers(content: str, owner: Optional[str] = None) -> Dict:
    """List the cookbook's configured servers and which one is the
    current default. Use this to decide where to download/serve a
    model, or to show the user options when the target host is
    ambiguous."""
    servers = await _cookbook_servers()
    hosts = servers.get("hosts") or []
    default = servers.get("default_host") or ""
    if not hosts:
        return {"output": "No cookbook servers configured. Downloads/serves default to localhost.", "servers": [], "default_host": "", "exit_code": 0}
    # Resolve which server is the default by its friendly name too.
    default_name = next((h.get("name") for h in hosts if h.get("host") == default and h.get("name")), default or "local")
    lines = [f"{len(hosts)} configured server(s) (default: {default_name}):"]
    for h in hosts:
        name = h.get("name") or "(unnamed)"
        host = h.get("host") or "local"
        mark = " ← default" if h.get("host") == default else ""
        env_bit = f" [{h.get('env')}: {h.get('envPath')}]" if h.get("env") and h.get("env") != "none" else ""
        plat = f" ({h.get('platform')})" if h.get("platform") else ""
        lines.append(f"- {name} → {host}{plat}{env_bit}{mark}")
    lines.append("\nRefer to servers by their name (e.g. download_model with host=\"gpu-box\").")
    return {"output": "\n".join(lines), "servers": hosts, "default_host": default, "exit_code": 0}


async def do_list_serve_presets(content: str, owner: Optional[str] = None) -> Dict:
    """List saved serve presets from cookbook_state.json. Each preset
    is a launch template: name, model, host, port, cmd. Use this to
    discover what the user has previously configured so you can
    launch by preset instead of fabricating tmux commands."""
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{_INTERNAL_BASE}/api/cookbook/state",
                                    headers=_internal_headers())
            state = resp.json() or {}
    except Exception as e:
        return {"error": f"Failed to fetch cookbook state: {e}", "exit_code": 1}

    presets = state.get("presets") or []
    if not presets:
        return {
            "output": "No serve presets saved. Tell the user to save one from the Cookbook UI first, or use serve_model with explicit repo_id + cmd + host.",
            "presets": [],
            "exit_code": 0,
        }
    lines = [f"{len(presets)} saved serve preset(s):"]
    for p in presets:
        if not isinstance(p, dict):
            continue
        name = p.get("name", "?")
        model = p.get("model") or p.get("modelId") or "?"
        host = p.get("host") or p.get("remoteHost") or "local"
        port = p.get("port", "")
        cmd = (p.get("cmd") or "").strip()
        bits = [f"- {name}: {model}", f"host={host}"]
        if port:
            bits.append(f"port={port}")
        lines.append("  ".join(bits))
        if cmd:
            cmd_preview = cmd if len(cmd) < 140 else cmd[:140] + "…"
            lines.append(f"    cmd: {cmd_preview}")
    return {"output": "\n".join(lines), "presets": presets, "exit_code": 0}


async def do_serve_preset(content: str, owner: Optional[str] = None) -> Dict:
    """Launch a saved serve preset by name. Resolves the preset's
    cmd + host + model from cookbook_state.json, then calls the
    standard model/serve endpoint. Saves the agent from having to
    reinvent tmux launch commands the user already saved."""
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    name = (args.get("name") or args.get("preset") or "").strip()
    dry_run = bool(args.get("dry_run", False))
    if not name:
        return {"error": "name (preset name) is required. Call list_serve_presets to see what's available.", "exit_code": 1}

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{_INTERNAL_BASE}/api/cookbook/state",
                                    headers=_internal_headers())
            state = resp.json() or {}
    except Exception as e:
        return {"error": f"Failed to fetch cookbook state: {e}", "exit_code": 1}

    presets = state.get("presets") or []
    # Match by exact name first, then case-insensitive substring.
    chosen = None
    lname = name.lower()
    for p in presets:
        if isinstance(p, dict) and (p.get("name") or "").lower() == lname:
            chosen = p
            break
    if chosen is None:
        for p in presets:
            if isinstance(p, dict) and lname in (p.get("name") or "").lower():
                chosen = p
                break
    if chosen is None:
        sample = ", ".join((p.get("name") or "?") for p in presets[:8] if isinstance(p, dict))
        return {"error": f"No preset matching {name!r}. Available: {sample or '(none)'}", "exit_code": 1}

    repo_id = chosen.get("model") or chosen.get("modelId") or ""
    cmd = (chosen.get("cmd") or "").strip()
    host = chosen.get("host") or chosen.get("remoteHost") or ""
    if not repo_id or not cmd:
        return {"error": f"Preset {chosen.get('name')!r} is missing model or cmd — can't launch.", "exit_code": 1}

    if dry_run:
        return {
            "output": (
                f"Dry run: would launch preset {chosen.get('name')!r}: {repo_id} "
                f"on {host or 'local'} with command {cmd!r}. No server was started."
            ),
            "dry_run": True,
            "preset": chosen.get("name") or name,
            "model": repo_id,
            "host": host,
            "command": cmd,
            "exit_code": 0,
        }

    payload: Dict[str, Any] = {"repo_id": repo_id, "cmd": cmd}
    if host:
        payload["remote_host"] = host
    # Resolve per-host env settings the same way the UI does — pulls
    # env_prefix (source ~/vllm-env/bin/activate), gpus, hf_token,
    # etc. from cookbook_state.env so launches actually find vllm.
    env_cfg = await _cookbook_env_for_host(host)
    if env_cfg.get("env_prefix"): payload["env_prefix"] = env_cfg["env_prefix"]
    if env_cfg.get("gpus"):       payload["gpus"]       = env_cfg["gpus"]
    if env_cfg.get("hf_token"):   payload["hf_token"]   = env_cfg["hf_token"]
    if env_cfg.get("platform"):   payload["platform"]   = env_cfg["platform"]
    if env_cfg.get("ssh_port"):
        payload["ssh_port"] = env_cfg["ssh_port"]

    try:
        from src.agent_runtime.local_model_control import model_control_headers
        with model_control_headers("serve_preset", content, owner, payload) as launch_headers:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(f"{_INTERNAL_BASE}/api/model/serve",
                                         json=payload, headers=launch_headers)
            data = resp.json()
        if data.get("ok"):
            sid = data.get("session_id", "?")
            endpoint_id = data.get("endpoint_id") or ""
            effective_cmd, runtime_port = _serve_response_metadata(data, cmd)
            if endpoint_id:
                endpoint_added = True
            else:
                endpoint_meta = await _ensure_served_endpoint(
                    model=repo_id,
                    cmd=effective_cmd,
                    host=host,
                    runtime_port=runtime_port,
                )
                endpoint_added = bool(endpoint_meta.get("added"))
                endpoint_id = endpoint_meta.get("endpoint_id", "") or endpoint_id
            registered = await _cookbook_register_task(
                session_id=sid, model=repo_id, host=host,
                cmd=effective_cmd, task_type="serve",
                endpoint_added=endpoint_added, endpoint_id=endpoint_id or "",
                runtime_port=runtime_port,
                platform=env_cfg.get("platform") or "",
                ssh_port=str(env_cfg.get("ssh_port") or ""),
            )
            note = "" if registered else " (state-write failed — task may not show in UI)"
            return {
                "output": f"Launched preset {chosen.get('name')!r}: {repo_id} on {host or 'local'} (session: {sid}){note}",
                "session_id": sid,
                "host": host,
                "endpoint_id": endpoint_id,
                "effective_cmd": effective_cmd,
                "runtime_port": runtime_port,
                "exit_code": 0,
            }
        return {"error": data.get("error") or data.get("detail") or "Serve failed", "exit_code": 1}
    except Exception as e:
        return {"error": str(e), "exit_code": 1}


async def do_list_cached_models(content: str, owner: Optional[str] = None) -> Dict:
    """List models already cached locally and/or on remote hosts.

    With no `host` arg, scans EVERY configured Cookbook server (and local)
    and aggregates — so the agent sees the full inventory in one call
    instead of having to query each server individually.
    """
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE  # shared, lives in facade
    import httpx
    try:
        args = _parse_tool_args(content) if content.strip() else {}
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}
    raw_host = (args.get("host") or "").strip()
    headers = _internal_headers()
    scan_errors = []

    async def _scan_one(host_label: str, host_val: str, ssh_port: str = "",
                        platform: str = "", model_dir: str = "") -> list:
        """Hit /api/model/cached for one host; tag each returned model with its source."""
        p: Dict[str, str] = {}
        if host_val:
            p["host"] = host_val
        # Caller-provided override beats per-server config beats nothing.
        if args.get("model_dir"):
            p["model_dir"] = args["model_dir"]
        elif model_dir:
            p["model_dir"] = model_dir
        if ssh_port:
            p["ssh_port"] = ssh_port
        elif args.get("ssh_port"):
            p["ssh_port"] = str(args["ssh_port"])
        if platform:
            p["platform"] = platform
        elif args.get("platform"):
            p["platform"] = args["platform"]
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.get(f"{_INTERNAL_BASE}/api/model/cached",
                                        params=p, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, dict) and data.get('error'):
                    scan_errors.append({
                        'host': host_label or 'local',
                        'reason': str(data.get('error'))[:500],
                    })
                    return []
            ms = data.get("models", []) if isinstance(data, dict) else (data or [])
            for m in ms:
                m["host"] = host_label or "local"
            return ms or []
        except Exception as e:
            logger.debug(f"list_cached_models scan({host_label}) failed: {e}")
            status = getattr(getattr(e, 'response', None), 'status_code', None)
            scan_errors.append({'host': host_label or 'local', 'reason': f'HTTP {status}' if status else type(e).__name__})
            return []

    # When the caller specifies a host explicitly, scan only that one (old behaviour).
    # Otherwise iterate every configured server + local so the agent doesn't
    # have to repeat the call per server.
    try:
        # Pull configured servers from cookbook state (used for resolving
        # modelDirs both when caller specifies a host and when we scan all).
        servers: list = []
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                st = await client.get(f"{_INTERNAL_BASE}/api/cookbook/state", headers=headers)
                st.raise_for_status()
                st_data = st.json() if st.headers.get("content-type", "").startswith("application/json") else {}
            servers = (st_data.get("env", {}) or {}).get("servers") or []
        except Exception as e:
            logger.debug(f"server list fetch failed: {e}")
            status = getattr(getattr(e, 'response', None), 'status_code', None)
            scan_errors.append({'host': 'server inventory', 'reason': f'HTTP {status}' if status else type(e).__name__})
            st_data = {}

        def _dirs_for(server_record: Dict[str, Any]) -> str:
            """Comma-joined modelDirs from a saved server record (Settings).

            Filters out the HF cache (~/.cache/huggingface/hub) — the backend
            scan script always scans it by default, so re-passing it as an
            extra model_dir is redundant AND confuses some path-handling
            edge cases where the extra dir suppresses the deeper scan.
            We only need to forward the NON-default dirs (e.g. /mnt/HADES/models).
            """
            mds = server_record.get("modelDirs") if isinstance(server_record, dict) else None
            HF_DEFAULTS = {"~/.cache/huggingface/hub", "~/.cache/huggingface"}
            if isinstance(mds, list):
                extras = [d for d in mds if isinstance(d, str) and d.strip() and d.strip() not in HF_DEFAULTS]
                return ",".join(extras)
            if isinstance(mds, str) and mds.strip() not in HF_DEFAULTS:
                return mds
            return ""

        if raw_host:
            host = await _resolve_cookbook_host(raw_host)
            # Find this host's saved record so its modelDirs apply too.
            srv = next(
                (s for s in servers if isinstance(s, dict)
                 and (s.get("name") == raw_host or s.get("host") == host or s.get("host") == raw_host)),
                {},
            )
            error_start = len(scan_errors)
            models = await _scan_one(raw_host, host, model_dir=_dirs_for(srv))
            # Friendly Cookbook names commonly double as SSH aliases. If a
            # saved LAN address goes stale after a reboot/network change,
            # retry the validated alias before declaring the server offline.
            # This is read-only and never mutates the saved configuration.
            if not models and len(scan_errors) > error_start and host != raw_host:
                try:
                    alias = validate_remote_host(raw_host)
                except Exception:
                    alias = None
                if alias:
                    configured_errors = scan_errors[error_start:]
                    del scan_errors[error_start:]
                    models = await _scan_one(
                        raw_host, alias, model_dir=_dirs_for(srv),
                    )
                    if not models:
                        scan_errors[error_start:error_start] = configured_errors
        else:
            # Always include local. Local's saved record is the one with no host.
            local_srv = next((s for s in servers if isinstance(s, dict) and not (s.get("host") or "").strip()), {})
            scans: list = [_scan_one("local", "", model_dir=_dirs_for(local_srv))]
            for s in servers:
                if not isinstance(s, dict):
                    continue
                name = s.get("name") or s.get("host")
                host_val = s.get("host") or ""
                if not host_val:
                    continue
                scans.append(_scan_one(
                    name,
                    host_val,
                    ssh_port=str(s.get("port") or ""),
                    platform=s.get("platform") or "",
                    model_dir=_dirs_for(s),
                ))
            results = await asyncio.gather(*scans, return_exceptions=False)
            # Dedupe by (host, repo_id) — same model could appear in both HF cache + Ollama list.
            seen = set()
            models: list = []
            for batch in results:
                for m in batch:
                    key = (m.get("host", ""), m.get("repo_id", ""))
                    if key in seen:
                        continue
                    seen.add(key)
                    models.append(m)
        if not models and scan_errors:
            return {'error': 'Cache inventory could not be verified; one or more server scans failed.',
                    'scan_errors': scan_errors, 'models': [], 'exit_code': 1}
        if not models:
            # Cache scans can miss models downloaded into the HF default cache
            # when the server has no explicit model_dir configured. Surface
            # completed Cookbook download tasks so the agent doesn't conclude
            # a model is absent and re-download it.
            downloaded = []
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    st = await client.get(f"{_INTERNAL_BASE}/api/cookbook/state", headers=headers)
                    state = st.json() if st.headers.get("content-type", "").startswith("application/json") else {}
                for t in (state.get("tasks") or []):
                    if not isinstance(t, dict) or t.get("type") != "download":
                        continue
                    if (t.get("status") or "").lower() not in {"done", "completed"}:
                        continue
                    task_host = t.get("remoteHost") or (t.get("payload") or {}).get("remote_host") or ""
                    if raw_host and task_host != raw_host:
                        continue
                    repo = t.get("modelId") or t.get("repoId") or (t.get("payload") or {}).get("repo_id") or t.get("name")
                    if repo and repo not in downloaded:
                        downloaded.append(repo)
            except Exception:
                downloaded = []
            host_str = f" on {raw_host}" if raw_host else ""
            if downloaded:
                lines = [f"No cache paths were detected{host_str}, but Cookbook has completed download task(s):"]
                lines.extend(f"- {repo} — downloaded via Cookbook task" for repo in downloaded)
                return {"output": "\n".join(lines), "models": [{"repo_id": repo, "source": "cookbook_task"} for repo in downloaded], "exit_code": 0}
            return {"output": f"No cached models found{host_str}.", "exit_code": 0}
        # Multi-host scan: group by host so the agent sees inventory per server.
        # Single-host scan: flat list (matches old output shape).
        if raw_host:
            lines = [f"{len(models)} cached model(s) on {raw_host}:"]
            for m in models:
                name = m.get("repo_id", "?")
                sz = m.get("size") or (f"{m.get('size_bytes', 0) / (1024**3):.1f}GB" if m.get("size_bytes") else "")
                inc = " (incomplete)" if m.get("has_incomplete") else ""
                kind = " [diffusion]" if m.get("is_diffusion") else ""
                lines.append(f"- {name}{kind} — {sz}{inc}")
        else:
            from collections import defaultdict as _dd
            by_host = _dd(list)
            for m in models:
                by_host[m.get("host", "local")].append(m)
            lines = [f"{len(models)} cached model(s) across {len(by_host)} server(s):"]
            for host_name in sorted(by_host.keys()):
                lines.append(f"\n[{host_name}]")
                for m in by_host[host_name]:
                    name = m.get("repo_id", "?")
                    sz = m.get("size") or (f"{m.get('size_bytes', 0) / (1024**3):.1f}GB" if m.get("size_bytes") else "")
                    inc = " (incomplete)" if m.get("has_incomplete") else ""
                    kind = " [diffusion]" if m.get("is_diffusion") else ""
                    backend = f" ({m.get('backend')})" if m.get("backend") else ""
                    lines.append(f"- {name}{kind}{backend} — {sz}{inc}")
        if scan_errors:
            warning = 'Cache inventory is incomplete; failed scans: ' + ', '.join(
                f"{item['host']} ({item['reason']})" for item in scan_errors)
            return {'output': warning + '\n\n' + '\n'.join(lines), 'models': models,
                    'error': warning, 'scan_errors': scan_errors, 'partial': True, 'exit_code': 1}
        return {"output": "\n".join(lines), "models": models, "exit_code": 0}
    except Exception as e:
        return {"error": str(e), "exit_code": 1}
