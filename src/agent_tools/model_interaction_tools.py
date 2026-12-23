"""model_interaction_tools.py - agent tools for talking to other models.

Owns the model-interaction tool implementations (chat_with_model, ask_teacher,
list_models) and their handler classes, registered in ``TOOL_HANDLERS``. Part
of the tool -> registry migration (#3629): the implementations were moved here
out of ``src.ai_interaction`` so dispatch flows through the registry instead of
the elif chain / dispatch_ai_tool in tool_execution.py.

Shared helpers that still live in ``src.ai_interaction`` and are used by tools
not yet migrated (``_resolve_model``, ``AI_CHAT_TIMEOUT``) are imported lazily
inside the functions to avoid an import cycle at module load.
"""
import asyncio
import logging
from typing import Dict, Optional

logger = logging.getLogger(__name__)


_TEACHER_SYSTEM_PROMPT = (
    "You are a senior AI mentor. A less capable model is stuck on a problem and asking for help. "
    "Provide clear, actionable guidance:\n"
    "1. Brief analysis of the problem\n"
    "2. Recommended approach (step by step)\n"
    "3. Key things to watch out for\n\n"
    "Be concise and practical. No preamble."
)


async def chat_with_model(content: str, session_id: Optional[str] = None, owner: Optional[str] = None) -> Dict:
    """Send a message to a specific model and return its response.

    Content format:
      Line 1: model_name (or model_name@endpoint_name)
      Line 2+: the message to send
    """
    from src.ai_interaction import _resolve_model, AI_CHAT_TIMEOUT
    from src.llm_core import llm_call_async

    lines = content.strip().split("\n", 1)
    if not lines or not lines[0].strip():
        return {"error": "First line must be the model name"}

    model_spec = lines[0].strip()
    message = lines[1].strip() if len(lines) > 1 else ""
    if not message:
        return {"error": "No message provided (line 2+ is the message)"}

    try:
        url, model, headers = await asyncio.to_thread(_resolve_model, model_spec, owner=owner)
    except ValueError as e:
        return {"error": str(e)}

    from src.model_policy import allowed_models_for_owner, is_model_allowed
    allowed = allowed_models_for_owner(owner)
    if allowed is not None and not is_model_allowed(model, allowed):
        return {"error": f"Your account is not allowed to use model '{model}'.", "exit_code": 1}

    try:
        response = await llm_call_async(
            url, model,
            [{"role": "user", "content": message}],
            headers=headers,
            timeout=AI_CHAT_TIMEOUT,
        )
        # Truncate very long responses
        if len(response) > 10000:
            response = response[:10000] + "\n... (truncated)"
        return {"model": model, "response": response}
    except Exception as e:
        logger.error(f"chat_with_model failed: {e}")
        return {
            "error": f"Failed to get response from {model_spec}: {e}",
            "untrusted_content": True,
        }


async def ask_teacher(content: str, session_id: Optional[str] = None, owner: Optional[str] = None) -> Dict:
    """Ask a more capable model for help.

    Content format:
      Line 1: model_name (or 'auto')
      Line 2+: the problem description
    """
    from src.ai_interaction import _resolve_model, AI_CHAT_TIMEOUT
    from src.llm_core import llm_call_async
    from src.settings import get_setting

    lines = content.strip().split("\n", 1)
    model_spec = lines[0].strip() if lines else "auto"
    problem = lines[1].strip() if len(lines) > 1 else ""

    if not problem:
        return {"error": "No problem description provided"}

    # A configured teacher_model is the admin's choice of who answers, so it
    # wins over whatever the calling model names on line 1. Otherwise a local
    # chat could send its content to any endpoint, paid cloud APIs included.
    configured = (get_setting("teacher_model", "") or "").strip()
    if configured:
        if model_spec.lower() not in ("auto", "", configured.lower()):
            logger.info("ask_teacher: ignoring requested model %r, teacher_model is pinned", model_spec)
        model_spec = configured
    elif model_spec.lower() in ("auto", ""):
        return {"error": "No teacher model configured. Specify a model name or set teacher_model in settings."}

    try:
        url, model, headers = await asyncio.to_thread(_resolve_model, model_spec, owner=owner)
    except ValueError as e:
        return {"error": str(e)}

    from src.model_policy import allowed_models_for_owner, is_model_allowed
    allowed = allowed_models_for_owner(owner)
    if allowed is not None and not is_model_allowed(model, allowed):
        return {"error": f"Your account is not allowed to use model '{model}'.", "exit_code": 1}

    try:
        response = await llm_call_async(
            url, model,
            [
                {"role": "system", "content": _TEACHER_SYSTEM_PROMPT},
                {"role": "user", "content": f"Problem:\n{problem}"},
            ],
            headers=headers,
            timeout=AI_CHAT_TIMEOUT,
        )
        if len(response) > 8000:
            response = response[:8000] + "\n... (truncated)"
        return {"model": model, "response": response, "teacher": True}
    except Exception as e:
        logger.error(f"ask_teacher failed: {e}")
        return {
            "error": f"Teacher call failed ({model_spec}): {e}",
            "untrusted_content": True,
        }


async def list_models(content: str, session_id: Optional[str] = None, owner: Optional[str] = None) -> Dict:
    """List all available models across configured endpoints.

    Content = optional filter keyword.
    """
    import json
    import httpx
    from src.database import SessionLocal, ModelEndpoint
    from src.llm_core import _detect_provider, ANTHROPIC_MODELS
    from src.auth_helpers import owner_filter
    from src.endpoint_resolver import resolve_endpoint_runtime, build_headers, build_models_url

    keyword = content.strip().lower() if content.strip() else None

    # ``list_models`` historically treated every filter as a literal model-ID
    # substring. For recommendation terms that produced an empty catalog even
    # though Odysseus already has a hardware detector and fit ranker. Preserve
    # the catalog behavior for real model/provider filters, but give these
    # semantic filters their expected read-only meaning.
    if keyword in {
        "recommended", "recommendation", "recommendations",
        "compatible", "hardware", "hardware fit", "best fit",
    }:
        from src.tool_security import owner_is_admin_or_single_user
        if not owner_is_admin_or_single_user(owner):
            return {
                "error": "Hardware fit recommendations require admin privileges.",
                "exit_code": 1,
            }
        from src.tools.system import do_app_api
        fit_result = await do_app_api(json.dumps({
            "action": "call",
            "method": "GET",
            "path": "/api/hwfit/models",
            "query": {"fit_only": "true", "limit": 5, "sort": "fit"},
        }), owner=owner)
        payload = fit_result.get("json") if isinstance(fit_result, dict) else None
        system = payload.get("system") if isinstance(payload, dict) else None
        models = payload.get("models") if isinstance(payload, dict) else None
        if isinstance(system, dict) and isinstance(models, list):
            gpu = system.get("gpu_name") or "No GPU detected"
            vram = system.get("gpu_vram_gb")
            count = system.get("gpu_count")
            backend = system.get("backend") or "unknown"
            lines = [
                "Detected hardware:",
                f"- GPU: {gpu}; count={count}; total VRAM={vram} GB; backend={backend}",
                f"- CPU: {system.get('cpu_name') or 'unknown'}; RAM={system.get('total_ram_gb')} GB",
                "Ranked compatible models:",
            ]
            compact_models = []
            for model_row in models[:5]:
                if not isinstance(model_row, dict):
                    continue
                compact = {
                    key: model_row.get(key)
                    for key in (
                        "name", "parameter_count", "quant", "required_gb",
                        "fit_level", "run_mode", "speed_tps", "score", "context",
                    )
                }
                compact_models.append(compact)
                lines.append(
                    "- {name}: params={parameter_count}, quant={quant}, required={required_gb} GB, "
                    "fit={fit_level}, mode={run_mode}, speed={speed_tps} tok/s, score={score}, context={context}".format(
                        **compact
                    )
                )
            return {
                "output": "\n".join(lines),
                "system": system,
                "models": compact_models,
                "exit_code": 0,
            }
        return fit_result

    db = SessionLocal()
    try:
        query = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)
        if owner:
            query = owner_filter(query, ModelEndpoint, owner)
        endpoints = query.all()
        if not endpoints:
            return {"results": "No enabled model endpoints configured."}

        result_lines = []
        total_models = 0

        for ep in endpoints:
            try:
                base, api_key = resolve_endpoint_runtime(ep, owner=owner)
            except Exception:
                continue
            provider = _detect_provider(base)
            headers = build_headers(api_key, base)

            model_ids = []
            if provider == "anthropic":
                model_ids = list(ANTHROPIC_MODELS)
            else:
                try:
                    models_url = build_models_url(base)
                    if models_url:
                        r = httpx.get(models_url, headers=headers, timeout=5)
                        r.raise_for_status()
                        data = r.json()
                        model_ids = [m.get("id") for m in (data.get("data") or []) if m.get("id")]
                        if not model_ids:
                            model_ids = [
                                m.get("name") or m.get("model")
                                for m in (data.get("models") or [])
                                if m.get("name") or m.get("model")
                            ]
                    else:
                        model_ids = json.loads(ep.cached_models or "[]")
                except Exception:
                    model_ids = ["(endpoint offline)"]

            if keyword:
                model_ids = [m for m in model_ids if keyword in m.lower() or keyword in (ep.name or "").lower()]

            from src.model_policy import allowed_models_for_owner, is_model_allowed
            allowed = allowed_models_for_owner(owner)
            if allowed is not None:
                model_ids = [m for m in model_ids if is_model_allowed(m, allowed)]

            if model_ids:
                result_lines.append(f"\n**{ep.name or base}** ({provider}):")
                for mid in model_ids:
                    result_lines.append(f"  - `{mid}`")
                    total_models += 1

        if not result_lines:
            return {"results": "No models found" + (f" matching '{keyword}'" if keyword else "") + "."}

        header = f"Available models ({total_models} total):"
        return {"results": header + "\n".join(result_lines)}
    except Exception as e:
        logger.error(f"list_models failed: {e}")
        return {"error": str(e)}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Handler classes registered in TOOL_HANDLERS
# ---------------------------------------------------------------------------

class ChatWithModelTool:
    async def execute(self, content: str, ctx: dict) -> Dict:
        return await chat_with_model(content, ctx.get("session_id"), owner=ctx.get("owner"))


class AskTeacherTool:
    async def execute(self, content: str, ctx: dict) -> Dict:
        return await ask_teacher(content, ctx.get("session_id"), owner=ctx.get("owner"))


class ListModelsTool:
    async def execute(self, content: str, ctx: dict) -> Dict:
        return await list_models(content, ctx.get("session_id"), owner=ctx.get("owner"))
