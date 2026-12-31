"""
ai_interaction.py

AI-to-AI interaction tools: pipeline and manage_memory, plus shared model
resolution (_resolve_model), the session-manager singleton, and dispatch_ai_tool.

As part of the tool -> registry migration (#3629), chat_with_model, ask_teacher
and list_models moved to src/agent_tools/model_interaction_tools.py, and
create_session, list_sessions, send_to_session and manage_session moved to
src/agent_tools/session_tools.py. Those modules reuse get_session_manager /
_resolve_model / AI_CHAT_TIMEOUT from here.

These are agent tools — the LLM writes fenced code blocks and they execute
through the standard agent_tools.py pipeline.
"""

import asyncio
import json
import logging
import re
import uuid
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from src.constants import GENERATED_IMAGES_DIR
from src.memory import MemoryStoreUnreadable, add_memory_vector

logger = logging.getLogger(__name__)

AI_CHAT_TIMEOUT = 120  # seconds for a single LLM call
MAX_DEBATE_ROUNDS = 5
MAX_PIPELINE_STEPS = 10

# ---------------------------------------------------------------------------
# Global managers (set from app.py, same pattern as _mcp_manager)
# _session_manager is kept as a local cache for performance (avoiding
# repeated get_session_manager_instance() calls). It's synced with
# the authoritative singleton in core.models.
_session_manager = None
_memory_manager = None
_memory_vector = None
_rag_manager = None
_personal_docs_manager = None


def set_session_manager(mgr):
    """Set the global session manager. Syncs local cache + core singleton."""
    global _session_manager
    _session_manager = mgr
    from core.models import set_session_manager_instance
    set_session_manager_instance(mgr)


def get_session_manager():
    """Get the global session manager."""
    return _session_manager


def set_memory_manager(mgr, vector=None):
    global _memory_manager, _memory_vector
    _memory_manager = mgr
    _memory_vector = vector


def get_memory_vector():
    """Return the process-wide memory vector store, if initialized."""
    return _memory_vector


def set_rag_manager(rag_mgr, personal_docs_mgr=None):
    global _rag_manager, _personal_docs_manager
    _rag_manager = rag_mgr
    _personal_docs_manager = personal_docs_mgr


# ---------------------------------------------------------------------------
# Model resolution
# ---------------------------------------------------------------------------

from src.endpoint_resolver import build_chat_url, build_headers, build_models_url, resolve_endpoint_runtime
from src.image_model_ids import (
    looks_like_image_generation_model,
    looks_like_video_generation_model,
    model_id_leaf,
)


def _resolve_model(spec: str, owner: Optional[str] = None, model_type: Optional[str] = None) -> Tuple[str, str, Dict]:
    """Resolve a model specifier to (endpoint_url, model_id, headers).

    Accepts:
      "model_name"              — searches all configured endpoints
      "model_name@endpoint_name" — looks up specific endpoint by display name

    Raises ValueError if model not found.
    """
    from src.database import SessionLocal, ModelEndpoint
    from src.llm_core import _detect_provider, ANTHROPIC_MODELS, httpx_get_kimi_aware
    from src.auth_helpers import owner_filter

    spec = spec.strip()
    target_endpoint_name = None

    if "@" in spec:
        model_name, target_endpoint_name = spec.rsplit("@", 1)
        model_name = model_name.strip()
        target_endpoint_name = target_endpoint_name.strip()
    else:
        model_name = spec

    def _json_list(value) -> list[str]:
        try:
            data = json.loads(value or "[]")
        except Exception:
            return []
        if not isinstance(data, list):
            return []
        return [str(x) for x in data if isinstance(x, (str, int, float)) and str(x)]

    def _image_like(name: str) -> bool:
        n = (name or "").lower()
        if looks_like_image_generation_model(n):
            return True
        return any(k in n for k in (
            "qwen-image", "qwen/image", "z-image", "flux", "stable-diffusion",
            "sdxl", "hidream", "boogu", "krea-2", "image-edit",
        ))

    db = SessionLocal()
    try:
        query = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)
        if model_type:
            query = query.filter(ModelEndpoint.model_type == model_type)
        if target_endpoint_name:
            query = query.filter(ModelEndpoint.name.ilike(f"%{target_endpoint_name}%"))
        if owner:
            query = owner_filter(query, ModelEndpoint, owner)
        endpoints = query.all()

        if not endpoints:
            raise ValueError("No enabled endpoints found" +
                             (f" matching '{target_endpoint_name}'" if target_endpoint_name else ""))

        for ep in endpoints:
            try:
                base, api_key = resolve_endpoint_runtime(ep, owner=owner)
            except Exception:
                continue
            provider = _detect_provider(base)
            headers = build_headers(api_key, base)

            if provider == "anthropic":
                # Anthropic: match against hardcoded model list
                matched = None
                for am in ANTHROPIC_MODELS:
                    if model_name.lower() in am.lower() or am.lower() in model_name.lower():
                        matched = am
                        break
                if matched:
                    return build_chat_url(base), matched, headers
            else:
                # OpenAI-compatible and native Ollama: probe the provider's model list.
                endpoint_reachable = False
                try:
                    models_url = build_models_url(base)
                    if models_url:
                        r = httpx_get_kimi_aware(models_url, headers, timeout=5)
                        r.raise_for_status()
                        endpoint_reachable = True
                        data = r.json()
                        items = data if isinstance(data, list) else (data.get("data") or [])
                        model_ids = [m.get("id") for m in items if isinstance(m, dict) and m.get("id")]
                        if not model_ids:
                            model_ids = [
                                m.get("name") or m.get("model")
                                for m in (data.get("models") or [])
                                if m.get("name") or m.get("model")
                            ]
                    else:
                        endpoint_reachable = True
                        model_ids = json.loads(ep.cached_models or "[]")
                except Exception:
                    model_ids = []
                    if getattr(ep, "image_api", None):
                        endpoint_reachable = True
                        model_ids = _json_list(getattr(ep, "cached_models", None))

                # Manual/local image endpoints are often registered with pinned
                # model ids, while /models may return a runtime alias or only the
                # served internal id. Include pinned/cached ids in the match set
                # so chat sessions using the HF repo id still resolve. Do not use
                # stale cached aliases when the endpoint itself is unreachable.
                if endpoint_reachable:
                    # Gateway image models may live in a dedicated catalogue,
                    # so explicitly pinned IDs are valid on mixed endpoints too.
                    extras = _json_list(getattr(ep, "pinned_models", None))
                    if model_type == "image":
                        extras += _json_list(getattr(ep, "cached_models", None))
                    for extra in extras:
                        if extra not in model_ids:
                            model_ids.append(extra)

                # Exact match first
                for mid in model_ids:
                    if mid.lower() == model_name.lower():
                        return build_chat_url(base), mid, headers

                # Partial match. An image-model spec must not snap to a chat
                # model that merely shares a prefix: "openai/gpt-5.4-image-2"
                # partially matches "gpt-5.4" on a direct OpenAI endpoint, which
                # then 400s because that chat model cannot generate images.
                partial = [
                    mid for mid in model_ids
                    if model_name.lower() in mid.lower() or mid.lower() in model_name.lower()
                ]
                if _image_like(model_name):
                    partial = [mid for mid in partial if _image_like(mid)]
                if partial:
                    return build_chat_url(base), partial[0], headers

                # Last resort for local image endpoints: if the requested model
                # name is clearly an image model, use the endpoint's first known
                # image model id. This prevents a harmless alias mismatch from
                # blocking image generation.
                if model_type == "image" and _image_like(model_name) and model_ids:
                    return build_chat_url(base), model_ids[0], headers

        raise ValueError(f"Model '{spec}' not found on any configured endpoint")
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------



async def stream_ai_tool(tool: str, content: str, session_id: Optional[str] = None, owner: Optional[str] = None):
    """Dispatcher for streaming AI tools. Yields events as async generator."""
    # Fallback: run non-streaming and yield final result
    desc, result = await dispatch_ai_tool(tool, content, session_id, owner=owner)
    yield {"_final": True, "desc": desc, "result": result}


async def do_pipeline(content: str, session_id: Optional[str] = None, owner: Optional[str] = None) -> Dict:
    """Execute a multi-step pipeline where each model's output feeds the next.

    Content format (JSON):
      {"steps": [
        {"model": "model_a", "instruction": "Draft an essay about X"},
        {"model": "model_b", "instruction": "Critique the following draft"},
        {"model": "model_a", "instruction": "Revise based on this critique"}
      ]}

    Or line format:
      Line 1: step1_model | step1_instruction
      Line 2: step2_model | step2_instruction
      ...
    """
    from src.llm_core import llm_call_async

    # Try JSON parse first
    steps = None
    try:
        data = json.loads(content.strip())
        if isinstance(data, dict) and "steps" in data:
            steps = data["steps"]
        elif isinstance(data, list):
            steps = data
    except (json.JSONDecodeError, TypeError):
        pass

    # Fall back to line format: model | instruction
    if not steps:
        steps = []
        for line in content.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            if "|" in line:
                parts = line.split("|", 1)
                steps.append({"model": parts[0].strip(), "instruction": parts[1].strip()})
            else:
                return {"error": "Each line must be: model | instruction (or use JSON format)"}

    if not steps:
        return {"error": "No pipeline steps provided"}
    if len(steps) > MAX_PIPELINE_STEPS:
        return {"error": f"Maximum {MAX_PIPELINE_STEPS} steps allowed"}

    # Resolve all models first (fail fast)
    from src.model_policy import allowed_models_for_owner, is_model_allowed
    allowed = allowed_models_for_owner(owner)
    resolved = []
    for i, step in enumerate(steps):
        model_spec = step.get("model", "").strip()
        instruction = step.get("instruction", "").strip()
        if not model_spec or not instruction:
            return {"error": f"Step {i + 1}: both 'model' and 'instruction' are required"}
        try:
            url, model, headers = await asyncio.to_thread(_resolve_model, model_spec, owner=owner)
            if allowed is not None and not is_model_allowed(model, allowed):
                return {
                    "error": f"Step {i + 1}: Your account is not allowed to use model '{model}'.",
                    "exit_code": 1,
                }
            resolved.append((url, model, headers, instruction))
        except ValueError as e:
            return {"error": f"Step {i + 1}: {e}"}

    # Execute pipeline
    step_outputs = []
    previous_output = None

    try:
        for i, (url, model, headers, instruction) in enumerate(resolved):
            if previous_output:
                user_content = (
                    f"Previous step's output:\n\n{previous_output}\n\n"
                    f"Your task: {instruction}"
                )
            else:
                user_content = instruction

            messages = [
                {"role": "system", "content": f"You are step {i + 1} in a processing pipeline. {instruction}"},
                {"role": "user", "content": user_content},
            ]

            response = await llm_call_async(
                url, model, messages, headers=headers, timeout=AI_CHAT_TIMEOUT
            )

            step_outputs.append({
                "step": i + 1,
                "model": model,
                "instruction": instruction,
                "output": response[:5000] if len(response) > 5000 else response,
            })

            previous_output = response

        # Build readable result
        result_lines = [f"# Pipeline Results ({len(resolved)} steps)\n"]
        for so in step_outputs:
            result_lines.append(f"## Step {so['step']}: {so['model']}")
            result_lines.append(f"*Instruction: {so['instruction']}*\n")
            result_lines.append(so["output"])
            result_lines.append("\n---\n")

        return {
            "results": "\n".join(result_lines),
            "steps": step_outputs,
            "final_output": previous_output,
        }
    except Exception as e:
        logger.error(f"pipeline failed at step {len(step_outputs) + 1}: {e}")
        return {
            "error": f"Pipeline failed at step {len(step_outputs) + 1}: {e}",
            "untrusted_content": True,
        }


# ---------------------------------------------------------------------------
# Session management tool
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Memory management tool
# ---------------------------------------------------------------------------

def _manage_memory_lines(content: str) -> list[str]:
    """Normalize the public JSON contract to the legacy line protocol."""
    raw_content = content.strip()
    if not raw_content.startswith("{"):
        return raw_content.split("\n")
    try:
        payload = json.loads(raw_content)
    except (TypeError, json.JSONDecodeError):
        return raw_content.split("\n")
    if not isinstance(payload, dict):
        return raw_content.split("\n")
    action = str(payload.get("action") or "").strip().lower()
    command = payload.get("command")
    if not action and isinstance(command, str) and command.strip():
        return command.strip().split("\n")
    command_lines: list[str] = []
    if isinstance(command, str) and command.strip():
        command_lines = command.strip().split("\n")
        if command_lines and command_lines[0].strip().lower() == action:
            command_lines = command_lines[1:]
    if action == "list":
        return [action, str(payload.get("category") or "")]
    if action == "add":
        text = payload.get("text") or (command_lines[0] if command_lines else "")
        category = payload.get("category") or (command_lines[1] if len(command_lines) > 1 else "fact")
        return [action, str(text), str(category)]
    if action == "edit":
        memory_id = payload.get("memory_id") or payload.get("id") or (command_lines[0] if command_lines else "")
        text = payload.get("text") or ("\n".join(command_lines[1:]) if len(command_lines) > 1 else "")
        return [action, str(memory_id), str(text)]
    if action == "delete":
        memory_id = payload.get("memory_id") or payload.get("id") or (command_lines[0] if command_lines else "")
        return [action, str(memory_id)]
    if action == "search":
        query = payload.get("text") or payload.get("query") or "\n".join(command_lines)
        return [action, str(query)]
    return [action] if action else raw_content.split("\n")

async def do_manage_memory(content: str, session_id: Optional[str] = None, owner: Optional[str] = None) -> Dict:
    """Manage memories: list, add, edit, delete, search.

    Content format:
      Line 1: action (list|add|edit|delete|search)
      Line 2+: action-specific params

    Actions:
      list                    — list all memories (optional line 2: category filter)
      add                     — line 2: text, optional line 3: category (fact|event|contact|preference)
      edit                    — line 2: memory_id, line 3: new text
      delete                  — line 2: memory_id
      search                  — line 2: query
    """
    if not _memory_manager:
        return {"error": "Memory manager not available"}

    from src.agent_runtime.owned_resources import active_owned_operation
    bound = active_owned_operation()
    if bound is not None:
        bound.validate()

    lines = _manage_memory_lines(content)
    if not lines:
        return {"error": "Need at least 1 line: action"}

    action = lines[0].strip().lower()

    if action == "list":
        category_filter = lines[1].strip().lower() if len(lines) > 1 and lines[1].strip() else None
        memories = _memory_manager.load(owner=owner)
        if category_filter:
            memories = [m for m in memories if m.get("category", "").lower() == category_filter]
        if not memories:
            return {"results": "No memories found" + (f" in category '{category_filter}'" if category_filter else "") + "."}

        result_lines = [f"Found {len(memories)} memory entries:\n"]
        for m in memories:
            cat = m.get("category", "fact")
            mid = m.get("id", "?")[:8]
            text = m.get("text", "")
            if len(text) > 150:
                text = text[:150] + "..."
            result_lines.append(f"- [{cat}] `{mid}` — {text}")
        return {"results": "\n".join(result_lines)}

    elif action == "add":
        if len(lines) < 2:
            return {"error": "Add needs line 2: memory text"}
        text = lines[1].strip()
        category = lines[2].strip().lower() if len(lines) > 2 and lines[2].strip() else "fact"
        if not text:
            return {"error": "Memory text cannot be empty"}

        # Strict load: this is a read-modify-write, and it is the path an
        # ordinary "remember that I prefer X" takes. Degrading to [] here would
        # save just this one entry over a store we only failed to read,
        # atomically destroying every memory in it (issue #5673).
        try:
            entry, action_taken = _memory_manager.remember(
                text,
                owner=owner,
                source="ai_agent",
                category=category,
                vector=_memory_vector,
            )
        except MemoryStoreUnreadable as e:
            logger.error("Refusing to add memory, store unreadable: %s", e)
            return {"error": "Memory store is temporarily unreadable — nothing was saved."}

        if action_taken != "noop":
            try:
                from src.event_bus import fire_event
                fire_event("memory_added", owner)
            except Exception:
                logger.debug("memory_added event dispatch failed", exc_info=True)

        verb = "updated" if action_taken == "supersede" else "added"
        return {"action": "add", "memory_id": entry["id"],
                "results": f"Memory {verb}: [{category}] {text}"}

    elif action == "edit":
        if len(lines) < 3:
            return {"error": "Edit needs line 2: memory_id, line 3: new text"}
        memory_id = lines[1].strip()
        new_text = lines[2].strip()
        if not memory_id:
            return {"error": "Edit needs line 2: memory_id"}
        if not new_text:
            return {"error": "New text cannot be empty"}

        try:
            memories = _memory_manager.load_all_for_update()
        except MemoryStoreUnreadable as e:
            logger.error("Refusing to edit memory, store unreadable: %s", e)
            return {"error": "Memory store is temporarily unreadable — nothing was saved."}
        found = False
        updated_entry = None
        for m in memories:
            if (m.get("id", "") == memory_id if bound is not None else m.get("id", "").startswith(memory_id)):
                # Verify ownership
                if owner and m.get("owner") != owner:
                    return {"error": f"Memory '{memory_id}' not found"}
                m["text"] = new_text
                m["timestamp"] = int(time.time())
                m["last_confirmed_at"] = int(time.time())
                found = True
                full_id = m["id"]
                updated_entry = m
                break
        if not found:
            return {"error": f"Memory '{memory_id}' not found"}
        _memory_manager.save(memories)

        # Update vector index
        if _memory_vector and hasattr(_memory_vector, 'healthy') and _memory_vector.healthy:
            add_memory_vector(_memory_vector, updated_entry, new_text)

        return {"action": "edit", "memory_id": memory_id,
                "results": f"Memory updated: {new_text}"}

    elif action == "delete":
        if len(lines) < 2:
            return {"error": "Delete needs line 2: memory_id"}
        memory_id = lines[1].strip()
        if not memory_id:
            return {"error": "Delete needs line 2: memory_id"}

        try:
            memories = _memory_manager.load_all_for_update()
        except MemoryStoreUnreadable as e:
            logger.error("Refusing to delete memory, store unreadable: %s", e)
            return {"error": "Memory store is temporarily unreadable — nothing was saved."}
        original_len = len(memories)
        full_id = None
        delete_id = None
        for m in memories:
            if (m.get("id", "") == memory_id if bound is not None else m.get("id", "").startswith(memory_id)):
                # Verify ownership
                if owner and m.get("owner") != owner:
                    return {"error": f"Memory '{memory_id}' not found"}
                full_id = m["id"]
                delete_id = m["id"]
                break
        memories = [m for m in memories if m.get("id") != delete_id]
        if len(memories) == original_len:
            return {"error": f"Memory '{memory_id}' not found"}
        _memory_manager.save(memories)

        # Remove from vector index
        if _memory_vector and full_id and hasattr(_memory_vector, 'healthy') and _memory_vector.healthy:
            try:
                _memory_vector.remove(full_id)
            except Exception:
                pass

        return {"action": "delete", "memory_id": memory_id,
                "results": f"Memory '{memory_id}' deleted"}

    elif action == "search":
        if len(lines) < 2:
            return {"error": "Search needs line 2: query"}
        query = lines[1].strip()
        memories = _memory_manager.load(owner=owner)
        query_lower = query.lower()
        exact_results = [m for m in memories if query_lower in (m.get("text", "").lower())]

        # An exact marker is commonly used to identify one record for an
        # edit/delete workflow.  Do not mix fuzzy neighbors into that result:
        # a semantically related record must never be mistaken for the exact
        # target of a destructive operation.
        exact_marker_query = bool(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{12,}", query)
        )
        if exact_results or exact_marker_query:
            vector_results = []
        elif hasattr(_memory_manager, 'get_relevant_memories'):
            vector_results = _memory_manager.get_relevant_memories(query, memories, threshold=0.05, max_items=20)
        else:
            vector_results = []
        seen = set()
        results = []
        for m in [*exact_results, *vector_results]:
            mid = m.get("id")
            if mid in seen:
                continue
            seen.add(mid)
            results.append(m)
            if len(results) >= 20:
                break

        # Keep a lexical safety net for short preference/identity queries. A
        # vector-only top-k result can bury an exact fact such as "Maya uses
        # Pacific time" beneath several related Maya fixture facts.
        if not exact_results and not exact_marker_query and len(results) < 20:
            query_terms = {
                token for token in re.findall(r"[a-z0-9]+", query_lower)
                if len(token) >= 4 and token not in {"what", "does", "with", "saved", "memory", "search", "look"}
            }
            lexical = []
            for memory in memories:
                text_lower = str(memory.get("text") or "").lower()
                overlap = sum(1 for token in query_terms if token in text_lower)
                if overlap:
                    lexical.append((overlap, memory))
            for _, memory in sorted(lexical, key=lambda item: (-item[0], str(item[1].get("id", "")))):
                mid = memory.get("id")
                if mid in seen:
                    continue
                seen.add(mid)
                results.append(memory)
                if len(results) >= 20:
                    break

        if not results:
            return {"results": f"No memories found matching '{query}'."}
        result_lines = [f"Found {len(results)} matching memories:\n"]
        for m in results:
            cat = m.get("category", "fact")
            mid = m.get("id", "?")[:8]
            text = m.get("text", "")
            result_lines.append(f"- [{cat}] `{mid}` — {text}")
        return {"results": "\n".join(result_lines)}

    else:
        return {"error": f"Unknown action '{action}'. Use: list, add, edit, delete, search"}


# ---------------------------------------------------------------------------
# RAG management tool
# ---------------------------------------------------------------------------

async def do_manage_rag(content: str, session_id: Optional[str] = None) -> Dict:
    """Manage RAG indexed documents: list, add_directory, remove_directory.

    Content format:
      Line 1: action (list|add_directory|remove_directory)
      Line 2: directory path (for add/remove)
    """
    lines = content.strip().split("\n")
    if not lines:
        return {"error": "No action specified"}
    action = lines[0].strip().lower()

    if action == "list":
        if not _personal_docs_manager:
            return {"results": "Personal docs manager not available. RAG may not be configured."}
        try:
            files = []
            if hasattr(_personal_docs_manager, 'index'):
                files = _personal_docs_manager.index or []
            dirs = []
            if hasattr(_personal_docs_manager, 'get_indexed_directories'):
                dirs = _personal_docs_manager.get_indexed_directories()

            result_lines = []
            if dirs:
                result_lines.append(f"**Indexed directories ({len(dirs)}):**")
                for d in dirs:
                    result_lines.append(f"  - `{d}`")
            if files:
                result_lines.append(f"\n**Indexed files ({len(files)}):**")
                for f in files[:50]:
                    name = f.get("name", str(f)) if isinstance(f, dict) else str(f)
                    result_lines.append(f"  - {name}")
                if len(files) > 50:
                    result_lines.append(f"  ... and {len(files) - 50} more")

            if not result_lines:
                return {"results": "No files or directories indexed in RAG."}
            return {"results": "\n".join(result_lines)}
        except Exception as e:
            return {"error": str(e)}

    elif action == "add_directory":
        if len(lines) < 2:
            return {"error": "add_directory needs line 2: directory path"}
        directory = lines[1].strip()

        import os
        directory = os.path.expanduser(directory)
        if not os.path.isdir(directory):
            return {"error": f"Directory not found: {directory}"}

        if not _rag_manager:
            return {"error": "RAG manager not available"}

        try:
            result = _rag_manager.index_personal_documents(directory)
            indexed = result.get("indexed", 0) if isinstance(result, dict) else 0
            return {"action": "add_directory", "directory": directory,
                    "results": f"Directory '{directory}' added to RAG index ({indexed} files indexed)"}
        except Exception as e:
            return {"error": f"Failed to index directory: {e}"}

    elif action == "remove_directory":
        if len(lines) < 2:
            return {"error": "remove_directory needs line 2: directory path"}
        directory = lines[1].strip()

        if not _personal_docs_manager:
            return {"error": "Personal docs manager not available"}

        try:
            if hasattr(_personal_docs_manager, 'remove_directory'):
                # Performs a targeted per-directory delete (#1660). The previous
                # unconditional _rag_manager.rebuild_index() here wiped the whole
                # collection on every remove (even for untracked dirs) and has
                # been removed.
                _personal_docs_manager.remove_directory(directory)
            return {"action": "remove_directory", "directory": directory,
                    "results": f"Directory '{directory}' removed from RAG index"}
        except Exception as e:
            return {"error": f"Failed to remove directory: {e}"}

    else:
        return {"error": f"Unknown action '{action}'. Use: list, add_directory, remove_directory"}


# ---------------------------------------------------------------------------
# UI control tool (returns events for frontend to apply)
# ---------------------------------------------------------------------------

async def do_ui_control(content: str, session_id: Optional[str] = None, owner: Optional[str] = None) -> Dict:
    """Control frontend UI: toggle settings, switch model, change theme.

    Content format:
      Line 1: action
      Line 2+: action-specific params

    Actions:
      toggle <name> <on|off>  — Toggle a setting (web, bash, rag, research, incognito, document_editor)
      set_mode <agent|chat>   — Switch between agent and chat mode
      switch_model <model>    — Change the model for the current session
      set_theme <preset>      — Apply a built-in theme preset (dark, light, midnight, cyberpunk, retrowave, forest, ocean, ume, terminal, organs, gpt, claude, cute, eclipse, porcelain, arcade, blueprint, monolith, yoyo)
      create_theme <name> <bg> <fg> <panel> <border> <accent> [key=val ...] — Create custom theme. Optional key=val: advanced color overrides AND background effects: bgPattern=<none|dots|synapse|rain|constellations|perlin-flow|petals|sparkles|embers>, bgEffectColor=#RRGGBB, bgEffectIntensity=<num>, bgEffectSize=<num>, frosted=true|false
      get_theme               — Return the last server-synchronized theme for this user
      open_panel <name> [view] — Open a panel; Cookbook views are download/models, launch/serve, active/running, dependencies, settings
      open_email_reply <uid> [folder] [reply|reply-all|ai-reply] [body text] — Open a reply draft document for an email; does not send. ALWAYS append the body text when the user told you what to say (one-shot draft); only omit body when the user just asked to "open a reply" without content.
      get_toggles             — Return current toggle states (server-side knowledge)
    """
    lines = content.strip().split("\n")
    if not lines:
        return {"error": "No action specified"}

    theme_args = None
    if content.lstrip().startswith('{'):
        import json
        try:
            theme_args = json.loads(content)
        except ValueError:
            return {"error": "Invalid UI action JSON."}
        if not isinstance(theme_args, dict) or theme_args.get('action') != 'create_theme':
            return {"error": "Structured UI action must be create_theme."}
        lines = ['create_theme']
    parts = lines[0].strip().split(None, 2)
    action = parts[0].lower()

    if action == "toggle":
        if len(parts) < 3:
            return {"error": "toggle needs: toggle <name> <on|off>"}
        toggle_name = parts[1].lower()
        state = parts[2].lower() in ("on", "true", "1", "yes", "enable", "enabled")
        # Friendly aliases — users say "shell" / "search" naturally.
        _toggle_aliases = {
            "shell": "bash",
            "terminal": "bash",
            "search": "web",
            "websearch": "web",
            "web_search": "web",
            "deepresearch": "research",
            "deep_research": "research",
            "documents": "document_editor",
            "doc": "document_editor",
            "docs": "document_editor",
            "private": "incognito",
        }
        toggle_name = _toggle_aliases.get(toggle_name, toggle_name)
        valid_toggles = {"web", "bash", "rag", "research", "incognito", "document_editor"}
        if toggle_name not in valid_toggles:
            return {"error": f"Unknown toggle '{toggle_name}'. Valid: {', '.join(sorted(valid_toggles))}"}
        return {
            "ui_event": "toggle",
            "toggle_name": toggle_name,
            "state": state,
            "results": f"Toggle '{toggle_name}' set to {'on' if state else 'off'}",
        }

    elif action == "set_mode":
        if len(parts) < 2:
            return {"error": "set_mode needs: set_mode <agent|chat>"}
        mode = parts[1].lower()
        if mode not in ("agent", "chat"):
            return {"error": f"Invalid mode '{mode}'. Use: agent, chat"}
        return {
            "ui_event": "set_mode",
            "mode": mode,
            "results": f"Mode changed to '{mode}'",
        }

    elif action == "switch_model":
        model_spec = " ".join(parts[1:]) if len(parts) > 1 else ""
        if not model_spec:
            model_spec = lines[1].strip() if len(lines) > 1 else ""
        if not model_spec:
            return {"error": "switch_model needs a model name"}

        # Resolve the model to validate it exists
        try:
            url, model_id, headers = await asyncio.to_thread(_resolve_model, model_spec, owner=owner)
        except ValueError as e:
            return {"error": str(e)}

        # Update current session's model if we have a session
        if session_id and _session_manager:
            from src.database import SessionLocal as SL2, Session as DbSess2
            db2 = SL2()
            try:
                db_s = db2.query(DbSess2).filter(DbSess2.id == session_id).first()
                if db_s:
                    db_s.endpoint_url = url
                    db_s.model = model_id
                    db2.commit()
            finally:
                db2.close()

            sess = _session_manager.get_session(session_id)
            if sess:
                sess.endpoint_url = url
                sess.model = model_id
                if headers:
                    sess.headers = headers

        return {
            "ui_event": "switch_model",
            "model": model_id,
            "endpoint_url": url,
            "results": f"Model switched to '{model_id}'",
        }

    elif action == "set_theme":
        theme_name = content.strip().partition(' ')[2].strip().lower().replace(' ', '-')
        # Theme colors are defined in static/js/theme.js on the frontend.
        # We pass the name; the frontend looks it up from presets + custom themes.
        # Also check user's custom themes stored in prefs.
        # Must match the THEMES keys in static/js/theme.js.
        from src.theme_palette import THEME_PRESETS
        known_presets = THEME_PRESETS
        custom_themes = {}
        try:
            from routes.prefs_routes import _load_for_user
            custom_themes = _load_for_user(owner).get("custom-themes", {}) or {}
        except Exception:
            pass
        all_known = set(known_presets) | set(custom_themes.keys())
        if theme_name not in all_known:
            custom_label = f" | Custom: {', '.join(sorted(custom_themes.keys()))}" if custom_themes else ""
            return {"error": f"Unknown theme '{theme_name}'. Available: {', '.join(sorted(known_presets))}{custom_label}"}
        try:
            from routes.prefs_routes import _load_for_user, _save_for_user
            prefs = _load_for_user(owner)
            previous = prefs.get("theme") if isinstance(prefs.get("theme"), dict) else {}
            stored = {"name": theme_name}
            if previous.get("name") == theme_name and isinstance(previous.get("colors"), dict):
                stored["colors"] = previous["colors"]
            elif isinstance(custom_themes.get(theme_name), dict):
                stored["colors"] = custom_themes[theme_name]
            theme_source = custom_themes.get(theme_name)
            if not theme_source and previous.get('name') == theme_name:
                theme_source = previous
            if isinstance(theme_source, dict):
                stored.update({k: v for k, v in theme_source.items() if k.startswith('bgEffect') or k in ('bgPattern', 'frosted')})
            prefs["theme"] = stored
            _save_for_user(owner, prefs)
        except Exception:
            pass
        return {
            "ui_event": "set_theme",
            "theme_name": theme_name,
            "results": f"Theme changed to '{theme_name}'",
        }

    elif action == "create_theme":
        import shlex
        try:
            if theme_args is not None:
                from src.theme_palette import normalize_theme_colors
                palette = normalize_theme_colors(theme_args.get('colors'))
                theme_name = theme_args.get('name')
                if not isinstance(theme_name, str) or not theme_name.strip():
                    return {"error": "name must be a nonempty theme name."}
                base = ('bg', 'fg', 'panel', 'border', 'accent')
                parts = ['create_theme', theme_name.strip(), *(palette[k] for k in base)]
                parts.extend(f'{k}={v}' for k, v in palette.items() if k not in base)
                from src.theme_palette import normalize_theme_background
                background = normalize_theme_background(theme_args.get('background'), palette['accent'])
                parts.extend(f'{k}={v}' for k, v in background.items())
            else:
                parts = shlex.split(content.strip())
        except ValueError as exc:
            return {"error": f"Invalid theme arguments: {exc}"}
        # create_theme <name> <bg> <fg> <panel> <border> <accent> [key=value ...]
        if len(parts) < 7:
            return {"error": "create_theme needs: create_theme <name> <bg> <fg> <panel> <border> <accent> (all hex colors). Optional advanced color key=value pairs (userBubbleBg, aiBubbleBg, bubbleBorder, sidebarBg, sectionAccent, brandColor, inputBg, inputBorder, sendBtnBg, sendBtnHover, codeBg, codeFg, toggleBg, toggleActive, accentPrimary, accentError). Optional background EFFECTS: bgPattern=<none|dots|synapse|rain|constellations|perlin-flow|petals|sparkles|embers>, bgEffectColor=#RRGGBB, bgEffectIntensity=<num e.g. 1>, bgEffectSize=<num e.g. 1>, frosted=true|false"}
        name = parts[1].lower().replace(" ", "-")
        colors = {"bg": parts[2], "fg": parts[3], "panel": parts[4], "border": parts[5], "red": parts[6]}
        # Validate base hex colors
        import re as _re
        for k, v in colors.items():
            if not _re.match(r'^#[0-9a-fA-F]{6}$', v):
                return {"error": f"Invalid hex color for {k}: '{v}'. Use format #RRGGBB"}
        # Parse optional advanced key=value pairs
        adv_keys = {
            "userBubbleBg", "aiBubbleBg", "bubbleBorder", "sidebarBg",
            "sectionAccent", "brandColor", "inputBg", "inputBorder",
            "sendBtnBg", "sendBtnHover", "codeBg", "codeFg",
            "toggleBg", "toggleActive", "accentPrimary", "accentError",
        }
        advanced = {}
        # Background-effect fields (animated pattern + frosted glass). Different
        # value types than the hex-only advanced keys, so parse separately.
        _BG_PATTERNS = {"none", "dots", "synapse", "rain", "constellations",
                        "perlin-flow", "petals", "sparkles", "embers",
                        "starfield-depth", "ascii-fireflies"}
        bg = {}
        for part in parts[7:]:
            if "=" not in part:
                continue
            ak, av = part.split("=", 1)
            if ak in adv_keys:
                if not _re.match(r'^#[0-9a-fA-F]{6}$', av):
                    return {"error": f"Invalid hex color for advanced key {ak}: '{av}'. Use format #RRGGBB"}
                advanced[ak] = av
            elif ak == "bgPattern":
                if av not in _BG_PATTERNS:
                    return {"error": f"Invalid bgPattern '{av}'. Use one of: {', '.join(sorted(_BG_PATTERNS))}"}
                bg["pattern"] = av
            elif ak == "bgEffectColor":
                if not _re.match(r'^#[0-9a-fA-F]{6}$', av):
                    return {"error": f"Invalid hex color for bgEffectColor: '{av}'. Use format #RRGGBB"}
                bg["effectColor"] = av
            elif ak in ("bgEffectIntensity", "bgEffectSize", "bgEffectSpeed"):
                try:
                    bg[ak[2].lower() + ak[3:]] = float(av)
                except ValueError:
                    return {"error": f"Invalid number for {ak}: '{av}'"}
            elif ak == "frosted":
                bg["frosted"] = av.lower() in ("true", "1", "yes", "on")
        if advanced:
            colors["advanced"] = advanced
        try:
            from routes.prefs_routes import _load_for_user, _save_for_user
            prefs = _load_for_user(owner)
            custom_themes = prefs.get("custom-themes")
            custom_themes = dict(custom_themes) if isinstance(custom_themes, dict) else {}
            custom_themes[name] = dict(colors)
            prefs["custom-themes"] = custom_themes
            prefs["theme"] = {"name": name, "colors": dict(colors)}
            for key, value in bg.items():
                stored_key = 'frosted' if key == 'frosted' else 'bg' + key[0].upper() + key[1:]
                custom_themes[name][stored_key] = value
                prefs['theme'][stored_key] = value
            _save_for_user(owner, prefs)
        except Exception:
            return {"error": "Could not save the theme. No theme change was applied; retry when preferences storage is available."}
        return {
            "ui_event": "create_theme",
            "theme_name": name,
            "colors": colors,
            "bg": bg or None,
            "results": f"Custom theme '{name}' created and applied"
                       + (f" with {len(advanced)} advanced overrides" if advanced else "")
                       + (f" + background effect ({bg.get('pattern', 'frosted' if bg.get('frosted') else 'custom')})" if bg else ""),
        }

    elif action == "highlight":
        selector = parts[1] if len(parts) > 1 else ""
        label = " ".join(parts[2:]) if len(parts) > 2 else ""
        if not selector:
            return {"error": "highlight needs: highlight <css-selector> [label]"}
        return {
            "ui_event": "highlight",
            "selector": selector,
            "label": label,
            "results": f"Highlighting '{selector}'",
        }

    elif action == "clear_highlight":
        return {
            "ui_event": "clear_highlight",
            "results": "Highlights cleared",
        }

    elif action == "open_panel":
        # Open a top-level panel/modal: documents/library, gallery,
        # calendar, email, sessions, notes, tasks, memories, skills, settings, theme, cookbook.
        panel = parts[1].lower() if len(parts) > 1 else ""
        view = ""
        view_label = ""
        target_date = ""
        _panel_aliases = {
            "documents": "documents",
            "document": "documents",
            "doc": "documents",
            "docs": "documents",
            "library": "documents",
            "doclib": "documents",
            "gallery": "gallery",
            "images": "gallery",
            "calendar": "calendar",
            "cal": "calendar",
            "schedule": "calendar",
            "email": "email",
            "emails": "email",
            "inbox": "email",
            "mail": "email",
            "sessions": "sessions",
            "chats": "sessions",
            "history": "sessions",
            "notes": "notes",
            "note": "notes",
            "todo": "notes",
            "todos": "notes",
            "tasks": "tasks",
            "task": "tasks",
            "memories": "memories",
            "memory": "memories",
            "brain": "memories",
            "skills": "skills",
            "settings": "settings",
            "preferences": "settings",
            "theme": "theme",
            "themes": "theme",
            "appearance": "theme",
            "cookbook": "cookbook",
            "models": "cookbook",
            "llm": "cookbook",
            "serve": "cookbook",
            "serving": "cookbook",
        }
        target = _panel_aliases.get(panel)
        if not target:
            return {"error": f"Unknown panel '{panel}'. Valid: documents, gallery, calendar, email, sessions, notes, tasks, memories, skills, settings, theme, cookbook."}
        if target == "cookbook":
            cookbook_views = {
                "models": ("Search", "models"), "model": ("Search", "models"),
                "download": ("Search", "models"), "search": ("Search", "models"),
                "serve": ("Serve", "launch"), "serving": ("Serve", "launch"),
                "launch": ("Serve", "launch"),
                "active": ("Running", "running"), "running": ("Running", "running"),
                "dependencies": ("Dependencies", "dependencies"),
                "dependency": ("Dependencies", "dependencies"),
                "settings": ("Settings", "settings"),
            }
            requested_view = parts[2].strip().lower() if len(parts) > 2 else ""
            # A panel alias can carry the subview intent by itself. Previously
            # `models` and `serve` were silently collapsed to bare Cookbook.
            resolved_view = cookbook_views.get(requested_view) or cookbook_views.get(panel)
            if resolved_view:
                view, view_label = resolved_view
        if target == "calendar":
            view_words = {"day", "week", "month", "year", "agenda"}
            tail_text = ""
            if len(parts) > 2:
                tail_text = parts[2]
            if len(lines) > 1:
                tail_text = " ".join(p for p in [tail_text, " ".join(line.strip() for line in lines[1:] if line.strip())] if p)
            tail = [p.strip().lower() for p in tail_text.split() if p.strip()]
            for i, token in enumerate(tail):
                if token in view_words:
                    view = token
                    target_date = " ".join(t for t in tail[i + 1:] if t != "view").strip()
                    break
            if not view and tail and tail[0] in view_words:
                view = tail[0]
                target_date = " ".join(tail[1:]).strip()
        payload = {
            "ui_event": "open_panel",
            "panel": target,
            "results": f"Opening {target} panel",
        }
        if panel != target:
            payload["requested_panel"] = panel
        if view:
            payload["view"] = view
            if view_label:
                payload["view_label"] = view_label
            payload["results"] = f"Opening {target} panel in {view_label or view} view"
        if target_date:
            payload["target_date"] = target_date
        return payload

    elif action == "open_email_reply":
        # Two forms supported:
        #   open_email_reply <uid> [folder] [reply|reply-all|ai-reply]
        #   open_email_reply <uid> [folder] [reply|reply-all|ai-reply]
        #     <body text on subsequent lines or after the mode token>
        # The body text (if any) gets pre-filled into the reply draft so the
        # agent can compose-and-open in one tool call instead of opening an
        # empty draft and leaving the user to wonder what happened.
        first_line = lines[0].strip()
        parts = first_line.split(maxsplit=4)
        uid = parts[1].strip() if len(parts) > 1 else ""
        folder = parts[2].strip() if len(parts) > 2 else "INBOX"
        mode = parts[3].strip().lower() if len(parts) > 3 else "reply"
        # Body: everything on the first line after the mode token, plus any
        # subsequent lines. Allows multi-line bodies.
        inline_body = parts[4] if len(parts) > 4 else ""
        rest_lines = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
        body = (inline_body + ("\n" + rest_lines if rest_lines else "")).strip()
        if not uid:
            return {"error": "open_email_reply needs: open_email_reply <uid> [folder] [reply|reply-all|ai-reply] [body text]"}
        if mode not in ("reply", "reply-all", "ai-reply"):
            mode = "reply"
        # Body is REQUIRED for the agent path. Opening an empty draft is what
        # users do by clicking the Reply button — they don't ask the agent
        # for that. Every agent invocation of open_email_reply MUST include
        # the body. Reject empty so the agent retries with the content the
        # user asked for. Exception: ai-reply mode triggers the existing
        # AI-Reply path on the frontend which generates its own body.
        if not body and mode != "ai-reply":
            return {
                "error": (
                    "open_email_reply called without body. The agent path REQUIRES a body — "
                    "opening an empty draft is the wrong response when the user asked you to write. "
                    "Re-call with the reply text included: "
                    f"`open_email_reply {uid} {folder or 'INBOX'} {mode} <your reply text here>`. "
                    "Compose the reply now based on the open email's content and the user's request, "
                    "then call this tool again with the body. Do NOT call create_document instead."
                ),
            }
        result = {
            "ui_event": "open_email_reply",
            "uid": uid,
            "folder": folder or "INBOX",
            "mode": mode,
            "results": f"Opening reply draft for email UID {uid}" + (" with pre-filled body" if body else ""),
        }
        if body:
            result["body"] = body
        return result

    elif action == "get_theme":
        from src.theme_palette import BACKGROUND_PATTERNS, THEME_PRESETS
        prefs = {}
        try:
            from routes.prefs_routes import _load_for_user
            prefs = _load_for_user(owner)
            saved = prefs.get("theme")
        except Exception:
            saved = None
        available = {'presets': list(THEME_PRESETS),
                     'custom_themes': sorted((prefs.get('custom-themes') or {}).keys()),
                     'background_patterns': list(BACKGROUND_PATTERNS)}
        name = str(saved.get("name") or "").strip() if isinstance(saved, dict) else ""
        if not name:
            return {
                "results": "The current client theme has not been synchronized to the server.",
                "theme_known": False,
                **available,
            }
        return {
            "results": f"Current theme: {name}",
            "current_theme": name,
            "theme_known": True,
            'colors': saved.get('colors'),
            'background': {k: v for k, v in saved.items() if k.startswith('bg') or k == 'frosted'},
            **available,
        }

    elif action == "get_toggles":
        return {
            "results": (
                "Toggle states are managed client-side in localStorage. "
                "Available toggles: web, bash, rag, research, incognito, document_editor. "
                "Use 'toggle <name> <on|off>' to change them."
            )
        }

    else:
        return {"error": f"Unknown action '{action}'. Use: toggle, set_mode, switch_model, set_theme, create_theme, get_theme, highlight, clear_highlight, get_toggles"}


# ---------------------------------------------------------------------------
# Image generation
# ---------------------------------------------------------------------------

# Message used whenever a generative image edit (object add/remove/replace,
# image generation) is requested but no image provider is configured. The
# photo-editor agent and the image tools surface this verbatim so the user gets
# a plain, actionable explanation instead of a silent substitute edit.
IMAGE_PROVIDER_REQUIRED_MESSAGE = (
    "Removing/adding objects needs an image generation provider; enable one in "
    "Settings > Models."
)


def image_editing_provider_available(owner: Optional[str] = None) -> bool:
    """True when an enabled, owner-visible image endpoint can serve AI edits.

    Generative operations (object add/remove/replace, image generation) require
    a configured image model. Local transforms (remove-bg, upscale, denoise,
    enhance-face) do not, but the photo-editor agent gates the whole generative
    request on this so it never falls back to deterministic approximations.
    """
    try:
        from src.settings import get_user_setting, load_settings

        if not load_settings().get("image_gen_enabled", True) or not get_user_setting("image_gen_enabled", owner=owner or "", default=True):
            return False
    except Exception:
        pass
    try:
        from src.database import SessionLocal, ModelEndpoint
        from src.auth_helpers import owner_filter

        db = SessionLocal()
        try:
            q = db.query(ModelEndpoint).filter(
                ModelEndpoint.is_enabled == True,  # noqa: E712
                ModelEndpoint.model_type == "image",
            )
            q = owner_filter(q, ModelEndpoint, owner)
            return q.first() is not None
        finally:
            db.close()
    except Exception:
        return False


def _uses_openrouter_chat_images(model_id: str) -> bool:
    # Legacy GPT-5 Image wrappers used chat completions. Newer models such as
    # gpt-5.4-image-2 are only served by OpenRouter's /images API.
    leaf = model_id_leaf(model_id).lower()
    return leaf in {"gpt-5-image", "gpt-5-image-mini"}


def _chat_image_results(data: dict) -> list:
    images = []
    for choice in data.get("choices") or []:
        message = choice.get("message") or {}
        for item in message.get("images") or []:
            url = (item.get("image_url") or {}).get("url")
            if not isinstance(url, str):
                continue
            if url.startswith("data:image/") and ";base64," in url:
                images.append({"b64_json": url.split(",", 1)[1]})
            elif url.startswith(("https://", "http://")):
                images.append({"url": url})
    return images


def _image_response_error(data: dict, model_id: str) -> Optional[str]:
    errors = [data.get("error")]
    errors.extend(choice.get("error") for choice in data.get("choices") or [])
    for error in errors:
        if not error:
            continue
        message = str(error.get("message") or "Image provider failed") if isinstance(error, dict) else str(error)
        hint = " Choose a currently supported image model in AI settings." if "deprecated" in message.lower() else ""
        return f"Image provider failed for '{model_id}': {message}{hint}"
    return None


async def do_generate_image(content: str, session_id: Optional[str] = None, owner: Optional[str] = None, *, incognito: bool = False) -> Dict:
    """Generate an image using an image-capable model (e.g. gpt-image-1).

    Content format:
      Line 1: prompt describing the image
      Line 2: model name (optional, default auto-detects: prefers gpt-image-1.5 > gpt-image-1)
      Line 3: size (optional, defaults to 1024x1024)
      Line 4: quality (optional, defaults to configured quality or medium — low, medium, high, auto)
    """
    import base64
    import httpx
    import os
    from pathlib import Path
    from src.url_safety import check_outbound_url, image_http_client

    if content.lstrip().startswith('{'):
        try:
            args = json.loads(content)
        except (TypeError, ValueError):
            return {"error": "Image arguments must be a JSON object"}
        if not isinstance(args, dict):
            return {"error": "Image arguments must be a JSON object"}
        prompt = str(args.get('prompt') or '').strip()
        model_spec = str(args.get('model') or '').strip()
        size = str(args.get('size') or '1024x1024')
        quality = str(args.get('quality') or '')
    else:
        lines = content.strip().split("\n")
        prompt = lines[0].strip() if lines else ""
        model_spec = lines[1].strip() if len(lines) > 1 and lines[1].strip() else ""
        size = lines[2].strip() if len(lines) > 2 and lines[2].strip() else "1024x1024"
        quality = lines[3].strip() if len(lines) > 3 and lines[3].strip() else ""

    if not prompt:
        return {"error": "Image prompt is required (line 1)"}

    # Load settings for defaults
    try:
        from src.settings import get_user_setting, load_settings
        _settings = load_settings()
    except Exception:
        _settings = {}
        def get_user_setting(key, owner="", default=None):
            return default

    # The administrator's global image-generation disable switch is authoritative.
    # Non-admin preferences cannot re-enable generation when disabled globally.
    if not _settings.get("image_gen_enabled", True):
        return {"error": "Image generation is disabled by the administrator."}
    if not get_user_setting("image_gen_enabled", owner=owner or "", default=True):
        return {"error": "Image generation is disabled by user preference."}

    # Use user- or admin-configured model/quality if not specified by the tool call
    if not model_spec:
        model_spec = get_user_setting("image_model", owner=owner, default="") or ""
    if not quality:
        quality = get_user_setting("image_quality", owner=owner, default="medium") or "medium"

    # A tool call may pass the current chat model (e.g. "gpt-5") as the image
    # model. POSTing that to /images/generations is a hard 400, so treat a
    # non-image model name as unset and fall through to auto-detection.
    def _is_chat_model_name(name: str) -> bool:
        leaf = model_id_leaf(str(name or "")).lower()
        if not leaf:
            return False
        if looks_like_image_generation_model(leaf):
            return False
        return not any(key in leaf for key in (
            "image", "dall-e", "flux", "diffusion", "sdxl", "sd3", "krea",
            "hidream", "qwen-image", "z-image", "boogu",
        ))

    from src.custom_image_api import is_custom_image_model as _is_custom_image_model
    if model_spec and _is_chat_model_name(model_spec) and not _is_custom_image_model(model_spec, owner):
        _configured_image_model = str(_settings.get("image_model", "") or "").strip()
        model_spec = (
            _configured_image_model
            if _configured_image_model and not _is_chat_model_name(_configured_image_model)
            else ""
        )

    # Auto-detect best available image model if still not set
    if not model_spec:
        for candidate in ("gpt-image-1.5", "gpt-image-1", "dall-e-3"):
            try:
                await asyncio.to_thread(_resolve_model, candidate, owner=owner)
                model_spec = candidate
                break
            except ValueError:
                continue
        # Fallback: find any locally registered image-type endpoint
        if not model_spec:
            try:
                from src.database import SessionLocal, ModelEndpoint
                from src.auth_helpers import owner_filter
                _idb = SessionLocal()
                try:
                    _img_q = _idb.query(ModelEndpoint).filter(
                        ModelEndpoint.is_enabled == True,
                        ModelEndpoint.model_type == "image",
                    )
                    if owner:
                        _img_q = owner_filter(_img_q, ModelEndpoint, owner)
                    _img_eps = _img_q.all()
                    for _iep in _img_eps:
                        _ibase = _iep.base_url.rstrip("/")
                        if not _ibase.endswith("/v1"):
                            _ibase += "/v1"
                        try:
                            async with image_http_client(timeout=3, model_endpoint=True) as client:
                                _r = await client.get(_ibase + "/models")
                            _r.raise_for_status()
                            _data = _r.json()
                            _ditems = _data if isinstance(_data, list) else (_data.get("data") or [])
                            _mids = [m.get("id") for m in _ditems if isinstance(m, dict) and m.get("id")]
                            if _mids:
                                model_spec = _mids[0]
                                break
                        except Exception:
                            continue
                finally:
                    _idb.close()
            except Exception:
                pass
        if not model_spec:
            return {"error": "No image model found. Configure one in Admin → Image Generation."}

    async def _resolve_image_model(model_name: str):
        def _call():
            # Try a plain by-name lookup first. Gateway endpoints (OpenRouter)
            # register as `llm` yet serve image models, and the image-typed
            # query's last-resort fallback would otherwise hijack a cloud model
            # onto the local image endpoint (gpt-5-image -> qwen-image-edit).
            try:
                return _resolve_model(model_name, owner=owner)
            except ValueError:
                pass
            try:
                return _resolve_model(model_name, owner=owner, model_type="image")
            except TypeError as exc:
                if "model_type" not in str(exc):
                    raise
                return _resolve_model(model_name, owner=owner)
        return await asyncio.to_thread(_call)

    # Resolve the model to find the right endpoint
    try:
        try:
            url, model_id, headers = await _resolve_image_model(model_spec)
        except ValueError:
            _lower_model_spec = model_spec.lower()
            if not (
                any(_name in _lower_model_spec for _name in ("gpt-image", "dall-e"))
                or looks_like_image_generation_model(_lower_model_spec)
            ):
                raise
            url, model_id, headers = await asyncio.to_thread(_resolve_model, model_spec, owner=owner)
    except ValueError:
        return {"error": f"No endpoint found with image model '{model_spec}'. "
                "Configure an OpenAI-compatible endpoint with image generation support."}

    # Detect if this is a GPT image model vs DALL-E vs local diffusion
    _model_leaf = model_id_leaf(model_id)
    is_gpt_image = _model_leaf.startswith("gpt-image") or (_model_leaf.startswith("gpt-") and "-image" in _model_leaf)
    is_dalle = _model_leaf.startswith("dall-e")
    is_local_diffusion = not is_gpt_image and not is_dalle

    # Build the images endpoint URL from the chat completions URL
    base_url = url.replace("/chat/completions", "").replace("/v1/messages", "").rstrip("/")

    # Custom (non-OpenAI) image APIs: config lives on the endpoint and maps a
    # generic prompt/size request onto the server's own path and fields.
    from src.custom_image_api import config_for_url, generate_image as _custom_image
    custom_cfg = await asyncio.to_thread(config_for_url, url, owner)
    if custom_cfg:
        custom = await _custom_image(
            custom_cfg,
            base_url=base_url,
            prompt=prompt,
            size=size,
            model_id=model_id,
            headers=headers,
        )
        if custom.get("error"):
            return {"error": custom["error"], "untrusted_content": True}
        custom_bytes = custom.get("image_bytes")
        if not custom_bytes:
            return {"error": "Image server returned no image", "untrusted_content": True}
        if incognito:
            custom_href = "data:image/png;base64," + base64.b64encode(custom_bytes).decode("ascii")
            custom_id = ""
        else:
            from pathlib import Path as _CustomPath

            custom_dir = _CustomPath(GENERATED_IMAGES_DIR)
            custom_dir.mkdir(parents=True, exist_ok=True)
            custom_filename = f"{uuid.uuid4().hex[:12]}.png"
            (custom_dir / custom_filename).write_bytes(custom_bytes)
            custom_href = f"/api/generated-image/{custom_filename}"
            custom_id = ""
            try:
                from src.database import SessionLocal as _CustomSL, GalleryImage as _CustomGallery

                custom_id = str(uuid.uuid4())
                _cdb = _CustomSL()
                try:
                    _cdb.add(_CustomGallery(
                        id=custom_id,
                        filename=custom_filename,
                        prompt=prompt,
                        model=model_id,
                        size=size,
                        quality="custom",
                        session_id=session_id,
                        owner=owner,
                    ))
                    _cdb.commit()
                finally:
                    _cdb.close()
            except Exception as _ce:
                logger.warning(f"Failed to save custom image to gallery: {_ce}")
                custom_id = ""
        return {
            "results": f"Generated image for: {prompt[:100]}",
            "image_url": custom_href,
            "image_id": custom_id,
            "image_prompt": prompt,
            "image_model": model_id,
            "image_size": size,
            "image_quality": "custom",
        }

    images_url = base_url + "/images/generations"
    from src.model_capability_readers.base import detect_vendor
    chat_images = detect_vendor(url) == "openrouter" and _uses_openrouter_chat_images(model_id)
    if detect_vendor(url) == "openrouter":
        images_url = base_url + "/images"
    if chat_images:
        images_url = base_url + "/chat/completions"

    # Capture the requested geometry before older OpenAI size restrictions.
    from src.image_model_ids import image_aspect_ratio
    try:
        requested_width, requested_height = (int(value) for value in size.lower().split("x"))
        requested_ratio = image_aspect_ratio(requested_width, requested_height)
    except (TypeError, ValueError):
        requested_ratio = "1:1"

    # Validate size for cloud image models (local diffusion accepts any WxH)
    valid_gpt_sizes = {"1024x1024", "1024x1536", "1536x1024", "auto"}
    valid_dalle3_sizes = {"1024x1024", "1024x1792", "1792x1024"}
    if is_gpt_image and size not in valid_gpt_sizes:
        size = "1024x1024"
    elif is_dalle and size not in valid_dalle3_sizes:
        size = "1024x1024"

    payload = {
        "model": model_id,
        "prompt": prompt,
        "n": 1,
        "size": size,
    }
    if detect_vendor(url) == "openrouter":
        payload.pop("size", None)
        payload["aspect_ratio"] = requested_ratio

    # xAI/Grok image endpoints reject the OpenAI `size` argument.
    if str(model_id or "").lower().split("/")[-1].startswith("grok-"):
        payload.pop("size", None)

    # GPT image models and local diffusion support quality; DALL-E does not
    if is_gpt_image or is_local_diffusion:
        if quality in ("low", "medium", "high", "auto"):
            payload["quality"] = quality
        else:
            payload["quality"] = "medium"
    # xAI/Grok rejects OpenAI `quality` too.
    if str(model_id or "").lower().split("/")[-1].startswith("grok-"):
        payload.pop("quality", None)

    logger.info(f"Image generation: model={model_id}, size={size}, quality={quality}, prompt={'[private]' if incognito else prompt[:80]}")

    try:
        # GPT image models can take 30-120s+ depending on quality
        async with image_http_client(
            timeout=httpx.Timeout(connect=30.0, read=300.0, write=30.0, pool=30.0), model_endpoint=True
        ) as client:
            request_payload = payload
            if chat_images:
                request_payload = {
                    "model": model_id,
                    "messages": [{"role": "user", "content": prompt}],
                    "modalities": ["image", "text"],
                    "stream": False,
                    "image_config": {"aspect_ratio": requested_ratio},
                }
            resp = await client.post(images_url, json=request_payload, headers=headers)

            if resp.status_code != 200:
                error_text = resp.text[:500]
                try:
                    err_json = resp.json()
                    error_text = err_json.get("error", {}).get("message", error_text) if isinstance(err_json.get("error"), dict) else str(err_json.get("error", error_text))
                except Exception:
                    pass
                return {
                    "error": f"Image generation failed ({resp.status_code}): {error_text}",
                    "untrusted_content": True,
                }

            data = resp.json()
            provider_error = _image_response_error(data, model_id)
            if provider_error:
                return {"error": provider_error, "untrusted_content": True}
            images = _chat_image_results(data) if chat_images else data.get("data", [])
            if not images:
                return {"error": (
                    f"Image model '{model_id}' returned no image. "
                    "Choose another image generation model in AI settings."
                )}

            img = images[0]
            image_url = None
            image_id = None

            def _save_to_gallery(filename: str) -> str:
                """Insert a GalleryImage row and return the new id (or '')."""
                try:
                    from src.database import SessionLocal as _GallerySL, GalleryImage
                    new_id = str(uuid.uuid4())
                    _gdb = _GallerySL()
                    _gdb.add(GalleryImage(
                        id=new_id,
                        filename=filename,
                        prompt=prompt,
                        model=model_id,
                        size=size,
                        quality=payload.get("quality", "medium"),
                        session_id=session_id,
                        owner=owner,
                    ))
                    _gdb.commit()
                    _gdb.close()
                    return new_id
                except Exception as _ge:
                    logger.warning(f"Failed to save gallery record: {_ge}")
                    return ""

            def _store_image(image_bytes):
                if incognito:
                    return 'data:image/png;base64,' + base64.b64encode(image_bytes).decode('ascii'), None
                img_dir = Path(GENERATED_IMAGES_DIR)
                img_dir.mkdir(parents=True, exist_ok=True)
                filename = f"{uuid.uuid4().hex[:12]}.png"
                img_path = img_dir / filename
                img_path.write_bytes(image_bytes)
                if owner:
                    from src.generated_images import register_generated_image
                    register_generated_image(filename, owner)
                return f"/api/generated-image/{filename}", _save_to_gallery(filename)

            # Private results stay in the response, never in the gallery or on disk.
            if img.get("b64_json"):
                image_url, image_id = _store_image(base64.b64decode(img['b64_json']))

            elif img.get("url"):
                # Download external URL and save locally (DALL-E returns temp URLs)
                result_url = img["url"]
                ok, reason = check_outbound_url(
                    result_url,
                    block_private=os.getenv("IMAGE_BLOCK_PRIVATE_IPS", "false").lower() == "true",
                )
                if not ok:
                    return {"error": f"Image API returned unsafe image URL: {reason}"}
                try:
                    async with image_http_client(timeout=60) as download:
                        dl_resp = await download.get(result_url)
                    if dl_resp.status_code == 200:
                        image_url, image_id = _store_image(dl_resp.content)
                    else:
                        image_url = result_url  # fallback to external URL
                except Exception as _dl_e:
                    logger.warning(f"Failed to download DALL-E image: {_dl_e}")
                    image_url = result_url  # fallback to external URL
            else:
                return {"error": "Image API returned unexpected format (no b64_json or url)"}

            return {
                "results": f"Generated image for: {prompt[:100]}",
                "image_url": image_url,
                "image_id": image_id,
                "image_prompt": prompt,
                "image_model": model_id,
                "image_size": size,
                "image_quality": payload.get("quality", "medium"),
            }

    except httpx.TimeoutException:
        return {"error": "Image generation timed out (300s). The model may be overloaded — try again or use quality=low."}
    except Exception as e:
        return {
            "error": f"Image generation error: {str(e)}",
            "untrusted_content": True,
        }


async def do_edit_image(
    prompt: str,
    image_path: str,
    model_spec: str = "",
    session_id: Optional[str] = None,
    owner: Optional[str] = None,
    size: str = "auto",
    quality: Optional[str] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    reference_paths: Optional[list] = None,
    incognito: bool = False,
) -> Dict:
    """Edit an uploaded image using the configured image endpoint."""
    import base64
    import httpx
    import mimetypes
    import os
    from pathlib import Path
    from src.url_safety import check_outbound_url, image_http_client

    prompt = (prompt or "").strip()
    if not prompt:
        return {"error": "Image edit prompt is required"}
    path = Path(image_path)
    if not path.exists() or not path.is_file():
        return {"error": "Attached image file was not found"}

    try:
        from src.settings import get_user_setting, load_settings
        _settings = load_settings()
    except Exception:
        _settings = {}
        def get_user_setting(key, owner="", default=None):
            return default

    if not model_spec:
        model_spec = get_user_setting("image_edit_model", owner=owner) or get_user_setting("image_model", owner=owner, default="")
    if quality is None:
        quality = get_user_setting("image_quality", owner=owner, default="medium") or "medium"
    if not model_spec:
        return {"error": "No image model selected for image editing"}
    # A video model (e.g. when the chat model is grok-imagine-video-*) cannot
    # serve /images/edits. Fall back to the configured image model instead of
    # forwarding it and surfacing the provider's 400.
    if looks_like_video_generation_model(model_spec):
        configured_edit = _settings.get("image_edit_model") or _settings.get("image_model", "")
        model_spec = (
            configured_edit
            if configured_edit and not looks_like_video_generation_model(configured_edit)
            else ""
        )
        if not model_spec:
            return {
                "error": "Select an image model for editing; video models cannot edit images."
            }

    try:
        try:
            def _call():
                try:
                    return _resolve_model(model_spec, owner=owner)
                except ValueError:
                    pass
                try:
                    return _resolve_model(model_spec, owner=owner, model_type="image")
                except TypeError as exc:
                    if "model_type" not in str(exc):
                        raise
                    return _resolve_model(model_spec, owner=owner)
            url, model_id, headers = await asyncio.to_thread(_call)
        except ValueError:
            url, model_id, headers = await asyncio.to_thread(_resolve_model, model_spec, owner=owner)
    except ValueError:
        return {"error": f"No endpoint found with image model '{model_spec}'."}

    requested_edit_size = size
    if not size or size == "auto":
        from PIL import Image
        from src.image_model_ids import image_edit_size
        try:
            with Image.open(path) as source:
                width, height = source.size
                # EXIF rotation changes the displayed portrait/landscape shape.
                if source.getexif().get(274) in {5, 6, 7, 8}:
                    width, height = height, width
            size = image_edit_size(model_id, width, height)
        except (OSError, ValueError, Image.DecompressionBombError):
            return {"error": "Could not read the attached image dimensions. Try a PNG, JPEG, or WebP image."}

    base_url = url.replace("/chat/completions", "").replace("/v1/messages", "").rstrip("/")
    edits_url = base_url + "/images/edits"
    from src.model_capability_readers.base import detect_vendor
    is_openrouter = detect_vendor(url) == "openrouter"
    is_grok_image = str(model_id or "").lower().split("/")[-1].startswith("grok-")
    mime = mimetypes.guess_type(str(path))[0] or "image/png"
    payload = {
        "model": model_id,
        "prompt": prompt,
        "n": "1",
        "size": size,
        "quality": quality if quality in ("low", "medium", "high", "auto") else "medium",
        "response_format": "b64_json",
    }
    request_id = uuid.uuid4().hex
    payload["request_id"] = request_id
    # xAI/Grok image endpoints reject OpenAI `size`/`quality` arguments.
    if str(model_id or "").lower().split("/")[-1].startswith("grok-"):
        payload.pop("size", None)
        payload.pop("quality", None)

    # Extra reference images for multi-image editing. The source image stays
    # first; providers that support composition receive the rest as additional
    # references (xAI accepts up to 5 inputs per edit).
    reference_path_list = []
    for reference in reference_paths or []:
        try:
            reference_path = Path(reference)
        except TypeError:
            continue
        if reference_path.exists() and reference_path.is_file():
            reference_path_list.append(reference_path)
    reference_path_list = reference_path_list[:4]
    if reference_path_list:
        logger.info("Image edit references: %d", len(reference_path_list))

    logger.info("Image edit: model=%s, size=%s, quality=%s, image=%s, prompt=%s", model_id, size, quality, '[private]' if incognito else path.name, '[private]' if incognito else prompt[:80])

    def _save_edited_image_to_gallery(filename: str) -> str:
        try:
            from src.database import SessionLocal as _GallerySL, GalleryImage
            new_id = str(uuid.uuid4())
            _gdb = _GallerySL()
            _gdb.add(GalleryImage(
                id=new_id,
                filename=filename,
                prompt=prompt,
                model=model_id,
                size=size,
                quality=payload.get("quality", "medium"),
                session_id=session_id,
                owner=owner,
            ))
            _gdb.commit()
            _gdb.close()
            return new_id
        except Exception as _ge:
            logger.warning("Failed to save edited image gallery record: %s", _ge)
            return ""

    def _save_image_bytes(image_bytes: bytes, suffix: str = ".png") -> tuple[str, str]:
        nonlocal size
        from io import BytesIO
        from PIL import Image
        with Image.open(BytesIO(image_bytes)) as output:
            size = f"{output.width}x{output.height}"
            image_mime = Image.MIME.get(output.format, 'image/png')
        if incognito:
            return 'data:' + image_mime + ';base64,' + base64.b64encode(image_bytes).decode('ascii'), ''
        img_dir = Path(GENERATED_IMAGES_DIR)
        img_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{uuid.uuid4().hex[:12]}{suffix}"
        (img_dir / filename).write_bytes(image_bytes)
        if owner:
            from src.generated_images import register_generated_image
            register_generated_image(filename, owner)
        return f"/api/generated-image/{filename}", _save_edited_image_to_gallery(filename)

    async def _try_local_img2img_fallback(client: httpx.AsyncClient) -> Optional[Dict[str, Any]]:
        """Try Odysseus' local diffusion img2img endpoint.

        Some self-hosted SD/SDXL endpoints expose text-to-image plus
        `/images/harmonize`/img2img, but not OpenAI's multipart
        `/images/edits`. For chat uploads ("image + prompt"), this gives the
        expected instruction-edit behavior instead of stopping at a 400.
        """
        harmonize_url = base_url + "/images/harmonize"
        try:
            image_bytes = path.read_bytes()
            image_b64 = base64.b64encode(image_bytes).decode()
            fallback_payload = {
                "image": image_b64,
                "prompt": prompt,
                "strength": 0.35,
                "steps": 0,
                "max_side": 1024,
            }
            if progress_callback:
                await progress_callback({
                    "status": "running",
                    "message": "Trying image-to-image fallback",
                    "step": 0,
                    "total": 0,
                })
            fallback_resp = await client.post(harmonize_url, json=fallback_payload, headers=headers)
            if fallback_resp.status_code == 404:
                return None
            if fallback_resp.status_code != 200:
                error_text = fallback_resp.text[:500]
                try:
                    err_json = fallback_resp.json()
                    error_text = err_json.get("detail") or err_json.get("error") or error_text
                except Exception:
                    pass
                return {
                    "error": f"Image edit fallback failed ({fallback_resp.status_code}): {error_text}",
                    "untrusted_content": True,
                }
            fallback_data = fallback_resp.json()
            image_b64 = fallback_data.get("image")
            if not image_b64:
                return {"error": "Image edit fallback returned no image"}
            image_url, image_id = _save_image_bytes(base64.b64decode(image_b64))
            return {
                "results": f"Edited image for: {prompt[:100]}",
                "image_url": image_url,
                "image_id": image_id,
                "image_prompt": prompt,
                "image_model": model_id,
                "image_size": size,
                "image_quality": payload.get("quality", "medium"),
                "edit_route": "img2img",
            }
        except httpx.TimeoutException:
            return {"error": "Image edit fallback timed out. The model may still be loading or overloaded."}
        except Exception as fallback_error:
            logger.warning("Image edit fallback failed: %s", fallback_error)
            return {"error": f"Image edit fallback error: {fallback_error}"}

    try:
        async with image_http_client(
            timeout=httpx.Timeout(connect=30.0, read=600.0, write=60.0, pool=30.0), model_endpoint=True
        ) as client:
            progress_task = None
            if progress_callback and not is_openrouter:
                progress_url = base_url + f"/images/progress/{request_id}"

                async def _poll_progress():
                    last_sig = None
                    while True:
                        try:
                            pr = await client.get(progress_url, headers=headers, timeout=5.0)
                            if pr.status_code == 404:
                                return
                            if pr.status_code == 200:
                                data = pr.json()
                                sig = (data.get("status"), data.get("step"), data.get("total"), data.get("percent"))
                                if sig != last_sig:
                                    last_sig = sig
                                    await progress_callback(data)
                                if data.get("status") in {"done", "error"}:
                                    return
                        except Exception:
                            return
                        await asyncio.sleep(1)

                progress_task = asyncio.create_task(_poll_progress())
            try:
                if is_openrouter:
                    # OpenRouter's Image API uses JSON reference images for
                    # edits, not OpenAI's multipart /images/edits protocol.
                    image_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
                    input_references = [{
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{image_b64}"},
                    }]
                    for reference_path in reference_path_list:
                        reference_mime = mimetypes.guess_type(str(reference_path))[0] or "image/png"
                        input_references.append({
                            "type": "image_url",
                            "image_url": {
                                "url": "data:" + reference_mime + ";base64," + base64.b64encode(reference_path.read_bytes()).decode("ascii"),
                            },
                        })
                    edit_payload = {
                        "model": model_id,
                        "prompt": prompt,
                        "n": 1,
                        "size": size,
                        "quality": payload["quality"],
                        "output_format": "png",
                        "input_references": input_references,
                    }
                    from src.image_model_ids import image_aspect_ratio
                    from PIL import Image as ReferenceImage
                    with ReferenceImage.open(path) as reference:
                        reference_width, reference_height = reference.size
                        if reference.getexif().get(274) in {5, 6, 7, 8}:
                            reference_width, reference_height = reference_height, reference_width
                    if requested_edit_size and requested_edit_size != "auto":
                        try:
                            reference_width, reference_height = (int(value) for value in requested_edit_size.lower().split("x"))
                        except (TypeError, ValueError):
                            pass
                    edit_payload.pop("size", None)
                    edit_payload["aspect_ratio"] = image_aspect_ratio(reference_width, reference_height)
                    if _uses_openrouter_chat_images(model_id):
                        content_parts = [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {
                                "url": f"data:{mime};base64,{image_b64}",
                            }},
                        ]
                        for reference_path in reference_path_list:
                            reference_mime = mimetypes.guess_type(str(reference_path))[0] or "image/png"
                            content_parts.append({
                                "type": "image_url",
                                "image_url": {
                                    "url": "data:" + reference_mime + ";base64," + base64.b64encode(reference_path.read_bytes()).decode("ascii"),
                                },
                            })
                        edit_payload = {
                            "model": model_id,
                            "messages": [{"role": "user", "content": content_parts}],
                            "modalities": ["image", "text"],
                            "stream": False,
                            "image_config": {"aspect_ratio": edit_payload["aspect_ratio"]},
                        }
                        resp = await client.post(base_url + "/chat/completions", json=edit_payload, headers=headers)
                    else:
                        resp = await client.post(base_url + "/images", json=edit_payload, headers=headers)
                elif is_grok_image:
                    # xAI's edit endpoint expects JSON with an image_url object.
                    image_b64 = base64.b64encode(path.read_bytes()).decode("ascii")
                    image_items = [{
                        "url": f"data:{mime};base64,{image_b64}",
                    }]
                    for reference_path in reference_path_list:
                        reference_mime = mimetypes.guess_type(str(reference_path))[0] or "image/png"
                        image_items.append({
                            "url": "data:" + reference_mime + ";base64," + base64.b64encode(reference_path.read_bytes()).decode("ascii"),
                        })
                    if len(image_items) > 1:
                        # xAI multi-image editing: refer to inputs as <IMAGE_0>,
                        # <IMAGE_1>, ...; the first image sets the output aspect.
                        image_hint = (
                            "Images are supplied in order: <IMAGE_0> is the base image; "
                            + " ".join(
                                f"<IMAGE_{index}> is a reference image."
                                for index in range(1, len(image_items))
                            )
                            + " "
                        )
                        edit_payload = {
                            "model": model_id,
                            "prompt": image_hint + prompt,
                            "images": image_items,
                        }
                    else:
                        edit_payload = {
                            "model": model_id,
                            "prompt": prompt,
                            "image": {
                                "url": image_items[0]["url"],
                                "type": "image_url",
                            },
                        }
                    resp = await client.post(edits_url, json=edit_payload, headers=headers)
                else:
                    if reference_path_list:
                        files = [("image[]", (path.name, path.read_bytes(), mime))]
                        for reference_index, reference_path in enumerate(reference_path_list):
                            reference_mime = mimetypes.guess_type(str(reference_path))[0] or "image/png"
                            files.append((
                                "image[]",
                                (f"reference{reference_index}{reference_path.suffix or '.png'}", reference_path.read_bytes(), reference_mime),
                            ))
                        resp = await client.post(edits_url, data=payload, files=files, headers=headers)
                    else:
                        with path.open("rb") as f:
                            files = {"image": (path.name, f, mime)}
                            resp = await client.post(edits_url, data=payload, files=files, headers=headers)
            finally:
                if progress_task:
                    progress_task.cancel()
                    try:
                        await progress_task
                    except asyncio.CancelledError:
                        pass

            if resp.status_code != 200:
                error_text = resp.text[:500]
                try:
                    err_json = resp.json()
                    err = err_json.get("error")
                    error_text = (
                        err.get("message", error_text)
                        if isinstance(err, dict)
                        else str(err or err_json.get("detail") or error_text)
                    )
                except Exception:
                    pass
                if is_grok_image and resp.status_code in (404, 405):
                    return {
                        "error": (
                            f"Grok image editing is not supported by this endpoint ({resp.status_code}). "
                            "Use text-to-image generation or choose an image-edit model."
                        ),
                        "untrusted_content": True,
                    }
                if not is_openrouter and not is_grok_image and resp.status_code in (400, 404, 405, 422):
                    fallback = await _try_local_img2img_fallback(client)
                    if fallback:
                        return fallback
                    if resp.status_code == 404:
                        return {
                            "error": (
                                f"The configured endpoint returned 404 for image editing with '{model_id}'. "
                                "Use it without an attached image for text-to-image generation, or serve an edit/img2img "
                                "model for attached-image prompts."
                            )
                        }
                return {
                    "error": f"Image edit failed ({resp.status_code}): {error_text}",
                    "untrusted_content": True,
                }

            data = resp.json()
            provider_error = _image_response_error(data, model_id)
            if provider_error:
                return {"error": provider_error, "untrusted_content": True}
            images = (_chat_image_results(data)
                      if is_openrouter and _uses_openrouter_chat_images(model_id)
                      else data.get("data", []))
            if not images:
                return {"error": "No image returned from edit API"}

            img = images[0]
            image_url = None
            image_id = None

            if img.get("b64_json"):
                image_url, image_id = _save_image_bytes(base64.b64decode(img.get("b64_json")))
            elif img.get("url"):
                result_url = img["url"]
                ok, reason = check_outbound_url(
                    result_url,
                    block_private=os.getenv("IMAGE_BLOCK_PRIVATE_IPS", "false").lower() == "true",
                )
                if not ok:
                    return {"error": f"Image edit API returned unsafe image URL: {reason}"}
                async with image_http_client(timeout=60) as download:
                    dl_resp = await download.get(result_url)
                if dl_resp.status_code != 200:
                    return {"error": f"Could not download edited image ({dl_resp.status_code})"}
                image_url, image_id = _save_image_bytes(dl_resp.content)
            else:
                return {"error": "Image edit API returned unexpected format (no b64_json or url)"}

            return {
                "results": f"Edited image for: {prompt[:100]}",
                "image_url": image_url,
                "image_id": image_id,
                "image_prompt": prompt,
                "image_model": model_id,
                "image_size": size,
                "image_quality": payload.get("quality", "medium"),
            }
    except httpx.TimeoutException:
        return {"error": "Image edit timed out. The model may still be loading or overloaded."}
    except Exception as e:
        return {
            "error": f"Image edit error: {str(e)}",
            "untrusted_content": True,
        }


# ---------------------------------------------------------------------------
# Dispatcher (called from agent_tools.execute_tool_block)
# ---------------------------------------------------------------------------

async def dispatch_ai_tool(
    tool: str, content: str, session_id: Optional[str] = None, owner: Optional[str] = None
) -> Tuple[str, Dict]:
    """Dispatch an AI interaction tool. Returns (description, result_dict)."""

    if tool == "pipeline":
        desc = "pipeline: running steps"
        result = await do_pipeline(content, session_id, owner=owner)

    elif tool == "manage_memory":
        action = content.split("\n")[0].strip()[:40]
        desc = f"manage_memory: {action}"
        result = await do_manage_memory(content, session_id, owner=owner)

    elif tool == "ui_control":
        action = content.split("\n")[0].strip()[:60]
        desc = f"ui_control: {action}"
        result = await do_ui_control(content, session_id, owner=owner)

    else:
        desc = f"unknown ai tool: {tool}"
        result = {"error": f"Unknown AI interaction tool: {tool}"}

    return desc, result


def _configured_video_model(owner: Optional[str] = None) -> str:
    """Return the first video model advertised by an enabled endpoint."""
    try:
        from src.database import SessionLocal, ModelEndpoint
        from src.auth_helpers import owner_filter

        db = SessionLocal()
        try:
            q = db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True)  # noqa: E712
            if owner:
                q = owner_filter(q, ModelEndpoint, owner)
            for endpoint in q.all():
                for raw in (
                    getattr(endpoint, "pinned_models", None),
                    getattr(endpoint, "cached_models", None),
                ):
                    if isinstance(raw, str):
                        try:
                            models = json.loads(raw or "[]")
                        except (TypeError, ValueError):
                            models = []
                    else:
                        models = raw or []
                    for model in models:
                        if looks_like_video_generation_model(str(model)):
                            return str(model)
        finally:
            db.close()
    except Exception:
        pass
    return ""


async def do_generate_video(
    prompt: str,
    image_path: Optional[str] = None,
    model_spec: str = "",
    session_id: Optional[str] = None,
    owner: Optional[str] = None,
    duration: int = 8,
    aspect_ratio: Optional[str] = None,
    resolution: Optional[str] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    incognito: bool = False,
) -> Dict:
    """Generate a video (text-to-video or image-to-video) with a video model."""
    import asyncio
    import base64
    import mimetypes
    from pathlib import Path

    import httpx

    prompt = (prompt or "").strip()
    path = None
    if image_path:
        path = Path(image_path)
        if not path.exists() or not path.is_file():
            return {"error": "The source image file was not found", "untrusted_content": True}
    if not prompt and not path:
        return {"error": "A prompt or a source image is required for video generation"}

    try:
        from src.settings import load_settings

        settings = load_settings()
    except Exception:
        settings = {}
    if not model_spec:
        model_spec = str(settings.get("video_model") or "").strip()
    if model_spec and not looks_like_video_generation_model(model_spec):
        model_spec = ""
    if not model_spec:
        model_spec = _configured_video_model(owner)
    if not model_spec:
        return {
            "error": "No video model is configured. Add an xAI endpoint that offers grok-imagine-video.",
            "untrusted_content": True,
        }

    try:
        url, model_id, headers = await asyncio.to_thread(_resolve_model, model_spec, owner)
    except ValueError as exc:
        return {"error": str(exc), "untrusted_content": True}
    if not looks_like_video_generation_model(model_id):
        return {
            "error": f"Model '{model_id}' is not a video generation model.",
            "untrusted_content": True,
        }

    base_url = (
        url.replace("/chat/completions", "").replace("/v1/messages", "").rstrip("/")
    )
    api_model = model_id.split("/")[-1] if str(model_id).count("/") else model_id
    try:
        duration = max(1, min(15, int(duration or 8)))
    except (TypeError, ValueError):
        duration = 8
    resolution = resolution if resolution in {"480p", "720p", "1080p"} else None
    aspect_ratio = aspect_ratio if aspect_ratio in {
        "1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9", "5:2",
    } else None

    payload: Dict[str, Any] = {"model": api_model, "duration": duration}
    if prompt:
        payload["prompt"] = prompt
    if aspect_ratio:
        payload["aspect_ratio"] = aspect_ratio
    if resolution:
        payload["resolution"] = resolution
    if path is not None:
        mime = mimetypes.guess_type(str(path))[0] or "image/png"
        payload["image"] = {
            "url": "data:" + mime + ";base64," + base64.b64encode(path.read_bytes()).decode(),
        }

    request_headers = {k: v for k, v in (headers or {}).items() if v}
    request_headers.setdefault("Content-Type", "application/json")
    timeout = httpx.Timeout(connect=30.0, read=180.0, write=180.0, pool=30.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.post(
                base_url + "/videos/generations", headers=request_headers, json=payload
            )
            if response.status_code != 200:
                detail = response.text[:500]
                try:
                    body = response.json()
                    err = body.get("error")
                    if isinstance(err, dict):
                        detail = err.get("message") or detail
                    elif err:
                        detail = err
                except Exception:
                    pass
                return {
                    "error": f"Video generation failed ({response.status_code}): {detail}",
                    "untrusted_content": True,
                }
            request_id = str((response.json() or {}).get("request_id") or "")
            if not request_id:
                return {"error": "Video provider returned no request id", "untrusted_content": True}

            video_url = ""
            for _ in range(150):
                await asyncio.sleep(4)
                poll = await client.get(
                    f"{base_url}/videos/{request_id}", headers=request_headers
                )
                if poll.status_code == 202:
                    continue
                if poll.status_code != 200:
                    detail = poll.text[:300]
                    code = ""
                    try:
                        body = poll.json() or {}
                        code = str(body.get("code") or "")
                        detail = body.get("error") or body.get("detail") or detail
                    except Exception:
                        pass
                    if "moderation" in code or "moderation" in str(detail).lower():
                        return {
                            "error": "Video generation was rejected by the provider's "
                            "content moderation. Try a different prompt or image.",
                            "untrusted_content": True,
                        }
                    return {
                        "error": f"Video generation failed ({poll.status_code}): {detail}",
                        "untrusted_content": True,
                    }
                data = poll.json() or {}
                status = str(data.get("status") or "").lower()
                if status == "failed":
                    err = data.get("error") or {}
                    return {
                        "error": "Video generation failed: "
                        + str(err.get("message") or "provider reported a failure"),
                        "untrusted_content": True,
                    }
                if progress_callback:
                    try:
                        await progress_callback({
                            "status": "running",
                            "message": "Rendering video",
                            "step": int(data.get("progress") or 0),
                            "total": 100,
                        })
                    except Exception:
                        pass
                if status == "done":
                    video = data.get("video") or {}
                    if video.get("respect_moderation") is False or not video.get("url"):
                        return {
                            "error": "Video generation was blocked or returned no video.",
                            "untrusted_content": True,
                        }
                    video_url = str(video["url"])
                    break
            if not video_url:
                return {"error": "Video generation timed out", "untrusted_content": True}

            download = await client.get(video_url)
            if download.status_code != 200 or not download.content:
                return {"error": "Could not download the generated video", "untrusted_content": True}
            video_bytes = download.content
    except Exception as exc:
        logger.warning(f"Video generation request failed: {exc}")
        return {"error": f"Video generation request failed: {exc}", "untrusted_content": True}

    if incognito:
        video_href = "data:video/mp4;base64," + base64.b64encode(video_bytes).decode()
        video_id = ""
    else:
        img_dir = Path(GENERATED_IMAGES_DIR)
        img_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{uuid.uuid4().hex[:12]}.mp4"
        (img_dir / filename).write_bytes(video_bytes)
        video_href = f"/api/generated-image/{filename}"
        video_id = ""
        try:
            from src.database import SessionLocal as _VideoSL, GalleryImage

            video_id = str(uuid.uuid4())
            db = _VideoSL()
            try:
                db.add(GalleryImage(
                    id=video_id,
                    filename=filename,
                    prompt=prompt,
                    model=model_id,
                    size=f"{duration}s",
                    quality=resolution or "",
                    session_id=session_id,
                    owner=owner,
                    file_size=len(video_bytes),
                ))
                db.commit()
            finally:
                db.close()
        except Exception as exc:
            logger.warning(f"Failed to save generated video: {exc}")
            video_id = ""

    return {
        "results": f"Generated video for: {prompt[:100] or 'image'}",
        "image_url": video_href,
        "image_id": video_id,
        "image_prompt": prompt,
        "image_model": model_id,
        "image_size": f"{duration}s",
        "image_quality": resolution or "",
        "video_url": video_href,
        "video_duration": duration,
    }
