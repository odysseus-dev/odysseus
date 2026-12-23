"""Main-engine client tool-result presentation.

The engine owns admission, execution, receipts, history and SSE ordering. These
synchronous projections observe a completed result and never authorize effects.
Model-visible result formatting remains owned by tool history and execution.
"""
from __future__ import annotations

import json
import re

from backend.agent.capabilities import EMAIL_DRAFT_TOOLS
from src.tool_capabilities import tool_result_is_successful
from src.turn_contract import canonical_tool


def render_tool_output(block, result, *, is_doc_tool, _truncate):
    """Render the client bubble, preserving legacy result-field precedence.

    ``_truncate`` is resolved by the engine per invocation for legacy patches.
    The executor result is observed without mutation.
    """
    if result.get("settlement_message"):
        return _truncate(result["settlement_message"])

    # Build output for frontend tool bubble.
    # Document tools get a short summary — content goes to the editor panel.
    output_text = ""
    if is_doc_tool and "action" in result:
        action = result["action"]
        title = result.get("title", "")
        ver = result.get("version", "?")
        if action == "create":
            output_text = f'Document created: "{title}" (v{ver})'
        elif action == "edit":
            output_text = f'Document edited: "{title}" (v{ver}, {result.get("applied", 0)} edit(s))'
        elif action == "update":
            output_text = f'Document updated: "{title}" (v{ver})'
    elif result.get("workspace_view") is not None:
        output_text = _truncate(result.get("output") or result.get("error") or "")
    elif "stdout" in result:
        # On a bash/python timeout the result carries error + (often
        # empty) stdout/stderr; fall back to the error so the "timed
        # out" reason reaches the UI instead of a blank result.
        raw = result["stdout"] or result["stderr"] or result.get("error", "")
        output_text = _truncate(raw)
    elif "output" in result:
        # bash / python canonical result: {"output": ..., "exit_code": ...}
        raw = result["output"] or ""
        output_text = _truncate(raw)
    elif "response" in result:
        # AI interaction tools (chat_with_model, send_to_session)
        label = result.get("model", result.get("session_name", "AI"))
        output_text = _truncate(f"{label}: {result['response']}")
    elif "content" in result:
        output_text = _truncate(result["content"])
    elif "results" in result:
        output_text = _truncate(result["results"])
    if block.tool_type == "manage_memory" and result.get("memory_id"):
        _memory_id_text = str(result.get("memory_id") or "").strip()
        if _memory_id_text and _memory_id_text not in output_text:
            output_text = (output_text.rstrip() + f"\nMemory id: {_memory_id_text}").strip()
    elif "session_id" in result and "name" in result:
        output_text = f"Session created: {result['name']} (id: {result['session_id']})"
    elif "success" in result:
        output_text = (
            f"Written: {result.get('path', '')}"
            if result["success"]
            else f"Error: {result.get('error', '')}"
        )
    elif "error" in result:
        output_text = _truncate(result["error"])

    return output_text


def email_draft_document_id(block, result):
    """The document of a drafted email. The email server names it only in its text."""
    if canonical_tool(block.tool_type) not in EMAIL_DRAFT_TOOLS or not tool_result_is_successful(result):
        return None
    named = re.findall(r"\(document ID: ([0-9a-fA-F-]{8,64})\)", str(result.get("stdout") or ""))
    return result.get("doc_id") or (named[-1] if named else None)


def tool_output_fields(block, result, *, full_command, tool_call_id,
                       is_doc_tool, _pending_ask_user_event):
    """Project client metadata without owning the action receipt or base event."""
    tool_output_data = {}
    # Keep exact arguments on email mutation events. The frontend uses
    # these UIDs to reconcile an agent cleanup immediately, even when
    # a provider returns only human-readable MCP text.
    if block.tool_type in {
        "bulk_email",
        "mcp__email__bulk_email",
        "delete_email",
        "mcp__email__delete_email",
        "unsubscribe_email",
        "mcp__email__unsubscribe_email",
        "private_browser",
        "mcp__private_browser",
    }:
        try:
            _email_tool_args = json.loads(full_command or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            _email_tool_args = None
        if isinstance(_email_tool_args, dict):
            tool_output_data["tool_args"] = _email_tool_args
    if tool_call_id:
        tool_output_data.update({"call_id": tool_call_id, "tool_call_id": tool_call_id})
    if block.tool_type == "manage_notes" and result.get("agent_edit") and result.get("note_id"):
        # A chat started from a note changed it: the Notes window
        # follows the edit and offers Undo (core.note_agent_scope).
        tool_output_data["note_edit"] = {"note_id": result["note_id"]}
    if is_doc_tool and "action" in result:
        tool_output_data.update({
            "doc_id": result.get("doc_id"),
            "document_action": result.get("action"),
            "document_title": result.get("title", ""),
            "document_language": result.get("language", ""),
            "document_version": result.get("version"),
            "document_content": result.get("content", ""),
        })
    elif draft_id := email_draft_document_id(block, result):
        tool_output_data.update({
            "doc_id": draft_id,
            "document_action": "create",
            "document_title": result.get("title", ""),
            "document_language": result.get("language", "email"),
            "document_version": result.get("version", 1),
            "document_content": result.get("content", ""),
        })
    if _pending_ask_user_event:
        # Keep enough state in the streamed tool result for alternate
        # clients to render the prompt without depending on event order.
        tool_output_data["ask_user"] = _pending_ask_user_event
    if "ui_event" in result:
        tool_output_data["ui_event"] = result["ui_event"]
        for k in (
            "toggle_name", "state", "mode", "model", "endpoint_url",
            "theme_name", "colors",
            # ui_control open_email_reply payload — without these the
            # frontend openReplyDraft bails on undefined uid and the
            # reply window silently never opens.
            "uid", "folder", "account_id",
            # Optional pre-filled body for open_email_reply so the
            # agent can compose-and-open in one tool call.
            "body",
            # ui_control open_panel payload
            "panel", "view", "target_date",
        ):
            if k in result:
                tool_output_data[k] = result[k]
    # Forward image data from image tools so the frontend can render it
    # immediately instead of waiting for a history reload.
    for k in ("image_url", "image_id", "image_prompt", "image_model", "image_size", "image_quality"):
        if k in result:
            tool_output_data[k] = result[k]
    # Forward screenshots from browser tools (base64 images)
    images = result.get("images")
    if isinstance(images, list) and images and isinstance(images[0], dict):
        mime, data = images[0].get("mimeType"), images[0].get("data")
        if mime in ("image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp") and isinstance(data, str) and data:
            tool_output_data["screenshot"] = f"data:{mime};base64,{data}"
    if block.tool_type == "manage_calendar":
        if result.get("uid"):
            tool_output_data["uid"] = result.get("uid")
        if result.get("anchor"):
            tool_output_data["anchor"] = result.get("anchor")
        if isinstance(result.get("events"), list):
            tool_output_data["events"] = result.get("events")
    # Keep entity ids on the streamed observation so the matching
    # tool icon can open the item directly without scraping prose.
    for key in (
        "memory_id", "note_id", "note_title", "task_id",
        "research_session_id", "skill_name", "session_id",
        "doc_id", "document_id", "uid",
    ):
        if result.get(key) is not None:
            tool_output_data[key] = result[key]
    # Forward a file-write diff for inline before/after rendering
    if "diff" in result:
        tool_output_data["diff"] = result["diff"]
    return tool_output_data
