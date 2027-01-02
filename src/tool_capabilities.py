"""Deterministic capability metadata for agent tools.

Model output requests an action; it never supplies the authority for that
action.  This module classifies the effects of each built-in tool and applies
run-local integrity gates before dispatch.
"""

from __future__ import annotations

import hashlib
import json
import logging
import ntpath
import os
import posixpath
import re
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Optional

from src.tool_security import BUILTIN_EMAIL_TOOLS, is_own_account_tool, is_public_blocked_tool


class ToolEffect(str, Enum):
    READ_PUBLIC = "read_public"
    READ_WORKSPACE = "read_workspace"
    READ_PRIVATE = "read_private"
    WRITE_WORKSPACE = "write_workspace"
    WRITE_PRIVATE = "write_private"
    EXECUTE_CODE = "execute_code"
    BROKERED_NETWORK_READ = "brokered_network_read"
    NETWORK_EGRESS = "network_egress"
    EXTERNAL_SIDE_EFFECT = "external_side_effect"
    UI_SIDE_EFFECT = "ui_side_effect"
    ADMIN_CHANGE = "admin_change"
    DESTRUCTIVE = "destructive"
    USER_INTERACTION = "user_interaction"


SIDE_EFFECTS = frozenset({
    ToolEffect.WRITE_PRIVATE, ToolEffect.WRITE_WORKSPACE, ToolEffect.EXECUTE_CODE,
    ToolEffect.EXTERNAL_SIDE_EFFECT, ToolEffect.DESTRUCTIVE, ToolEffect.ADMIN_CHANGE,
    ToolEffect.UI_SIDE_EFFECT,
})


class ResultIntegrity(str, Enum):
    SYSTEM = "system"
    WORKSPACE_UNTRUSTED = "workspace_untrusted"
    EXTERNAL_UNTRUSTED = "external_untrusted"


@dataclass(frozen=True)
class ToolCapabilities:
    effects: frozenset[ToolEffect]
    result_integrity: ResultIntegrity = ResultIntegrity.SYSTEM
    known: bool = True


def _capabilities(
    *effects: ToolEffect,
    result_integrity: ResultIntegrity = ResultIntegrity.SYSTEM,
) -> ToolCapabilities:
    return ToolCapabilities(frozenset(effects), result_integrity)


_REGISTRY: dict[str, ToolCapabilities] = {}


def _register(
    names: Iterable[str],
    *effects: ToolEffect,
    result_integrity: ResultIntegrity = ResultIntegrity.SYSTEM,
) -> None:
    capabilities = _capabilities(*effects, result_integrity=result_integrity)
    for name in names:
        if name in _REGISTRY:
            raise RuntimeError(f"Duplicate tool capability classification: {name}")
        _REGISTRY[name] = capabilities


_register(
    {"ask_user", "update_plan"},
    ToolEffect.USER_INTERACTION,
)
_register(
    {
        "list_cached_models",
        "list_cookbook_servers",
        "list_downloads",
        "list_models",
        "list_serve_presets",
        "list_served_models",
    },
    ToolEffect.READ_PRIVATE,
    # These readers return provider-controlled model identifiers or durable
    # user/admin-authored Cookbook and process state.  Local brokering does not
    # make the returned text server-authored.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"search_hf_models"},
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"get_workspace", "glob", "grep", "ls", "read_file"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {"get_weather", "private_browser", "web_search", "youtube_tool"},
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"web_fetch"},
    ToolEffect.BROKERED_NETWORK_READ,
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"pdf_extract"},
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"inspect_media", "extract_text", "transcribe_media"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {
        "list_email_accounts",
        "list_emails",
        "read_email",
        "scan_spam",
        "resolve_contact",
        "scan_email_unsubscribes",
        "search_chats",
        "search_emails",
        "list_sessions",
        "tail_serve_output",
        "vault_get",
        "vault_search",
    },
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"bash", "host_shell", "manage_bg_jobs", "python"},
    ToolEffect.EXECUTE_CODE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {"apply_patch", "edit_file", "write_file"},
    ToolEffect.WRITE_WORKSPACE,
    # Successful writes include unified diffs that can echo arbitrary existing
    # workspace content back into the next model round.
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {
        "create_document",
        "manage_calendar",
        "manage_contact",
        "manage_documents",
        "manage_memory",
        "manage_notes",
        "manage_research",
        "manage_session",
        "manage_skills",
        "manage_tasks",
        "todowrite",
    },
    ToolEffect.WRITE_PRIVATE,
)
_register(
    {
        "ai_draft_email_reply",
        "create_session",
        "draft_email",
        "draft_email_reply",
    },
    ToolEffect.WRITE_PRIVATE,
    # These tools resolve user-configured endpoints/accounts or read stored
    # email content before returning model-visible status text.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"suggest_document"},
    ToolEffect.WRITE_PRIVATE,
    # Failed/partial suggestions return stored-source repair hints. Successful
    # suggestions can resolve rendered FIND text back to stored HTML source.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"edit_document", "update_document"},
    ToolEffect.WRITE_PRIVATE,
    # These tools can echo stored document content that was not present in
    # their arguments.  edit_document returns the complete edited document;
    # update_document also preserves stored email headers/thread history.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"pipeline"},
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"send_to_session"},
    ToolEffect.NETWORK_EGRESS,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"chat_with_model", "ask_teacher"},
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"download_attachment"},
    ToolEffect.READ_PRIVATE,
    ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"edit_image", "generate_image", "generate_video", "trigger_research"},
    ToolEffect.NETWORK_EGRESS,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"ai_edit_image"},
    ToolEffect.NETWORK_EGRESS,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"get_editor_screenshot"},
    ToolEffect.READ_PRIVATE,
    # Canvas pixels and bridge exception text come from the UI/runtime.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"plan_edit"},
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"run_editor_command"},
    ToolEffect.READ_PRIVATE,
    ToolEffect.WRITE_PRIVATE,
    ToolEffect.UI_SIDE_EFFECT,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {
        "archive_email",
        "block_sender",
        "bulk_email",
        "manage_email_state",
        "mark_email_read",
        "reply_to_email",
        "send_email",
        "unsubscribe_email",
    },
    ToolEffect.EXTERNAL_SIDE_EFFECT,
    # Email action results can include stored headers/account labels or remote
    # SMTP/IMAP responses, even when the action itself succeeded.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"delete_email"},
    ToolEffect.EXTERNAL_SIDE_EFFECT,
    ToolEffect.DESTRUCTIVE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"ui_control"},
    ToolEffect.UI_SIDE_EFFECT,
    # Model switches and custom-theme validation read mutable user settings.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {
        "cancel_download",
        "download_model",
        "serve_model",
        "serve_preset",
        "stop_served_model",
        "vault_unlock",
    },
    ToolEffect.ADMIN_CHANGE,
    # Cookbook/process operations can return stored presets, provider data,
    # remote shell output, and command errors.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {
        "api_call",
        "app_api",
        "manage_endpoints",
        "manage_mcp",
        "manage_settings",
        "manage_tokens",
        "manage_webhooks",
    },
    ToolEffect.ADMIN_CHANGE,
    # api_call/app_api return remote or stored application data, and the
    # admin managers can echo user-controlled configuration.  Conservatively
    # retain the action effect while treating every successful result as data.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)


TOOL_CAPABILITIES: Mapping[str, ToolCapabilities] = MappingProxyType(dict(_REGISTRY))
KNOWN_CAPABILITY_TOOLS = frozenset(TOOL_CAPABILITIES)

@dataclass(frozen=True)
class QualifiedNativeCapability:
    """Host declaration for a native operation with a reviewed execution contract."""

    identity: tuple[str, str, str]
    argument_schema_json: str
    adapter: str
    execution_version: int
    normalization: str
    scope: str
    effects: frozenset[ToolEffect]
    result_integrity: ResultIntegrity
    guarantees: str
    policy_epoch: int
    allows_exact_approval: bool = True

    @property
    def argument_schema(self) -> dict:
        return json.loads(self.argument_schema_json)

    @property
    def material_revision(self) -> str:
        from src.agent_runtime.authority import _json

        material = {
            "format": "odysseus-native-operation-v1",
            "identity": self.identity,
            "arguments": self.argument_schema,
            "adapter": self.adapter,
            "execution_version": self.execution_version,
            "normalization": self.normalization,
            "scope": self.scope,
            "effects": sorted(effect.value for effect in self.effects),
            "result_integrity": self.result_integrity.value,
            "guarantees": self.guarantees,
        }
        return hashlib.sha256(_json(material).encode("ascii")).hexdigest()

    @property
    def plan_readable(self) -> bool:
        return self.effects == frozenset({ToolEffect.READ_WORKSPACE})

    def canonical_input(self, content: str) -> str:
        """Validate bounded structured input, preserving legacy empty blocks."""
        if self.identity[2] == "get_workspace":
            if not isinstance(content, str) or len(content) > 4096:
                raise ValueError("Workspace arguments must be a bounded JSON object")
            from src.agent_runtime.authority import _invalid_constant, _json, _pairs
            import jsonschema

            try:
                value = json.loads(content if content.strip() else "{}",
                                   object_pairs_hook=_pairs, parse_constant=_invalid_constant)
            except RecursionError as error:
                raise ValueError("Workspace arguments exceed the supported nesting") from error
            if not isinstance(value, dict):
                raise ValueError("Workspace arguments must be a JSON object")
            try:
                jsonschema.validate(value, self.argument_schema)
            except jsonschema.ValidationError as error:
                raise ValueError("Workspace arguments disagree with the host schema") from error
            return _json(value)

        if self.identity[2] == "create_document":
            if not isinstance(content, str) or len(content) > 2 * 1024 * 1024:
                raise ValueError("Document creation arguments must be a bounded string under 2MB")
            if not content.strip():
                raise ValueError("Document creation requires a valid title")
            from src.agent_tools.document_tools import _parse_document_creation
            from src.agent_runtime.document_creation import extract_internal_upload_ids

            draft = _parse_document_creation(content)
            if not draft.title or not draft.title.strip():
                raise ValueError("Document creation requires a valid title")
            if draft.language not in {"markdown", "text", "plain"}:
                raise ValueError("Only attachment-free text documents are qualified")
            if extract_internal_upload_ids(draft.content):
                raise ValueError("Document content must not contain internal upload references")
            return content

        raise ValueError(f"Unsupported qualified native capability: {self.identity}")


# Advance execution_version when handler semantics change independently of
# the fields below. Advance policy_epoch when the host withdraws old approvals.
_WORKSPACE_CAPABILITY = QualifiedNativeCapability(
    identity=("native", "odysseus", "get_workspace"),
    argument_schema_json='{"type":"object","properties":{},"additionalProperties":false}',
    adapter="src.agent_tools.filesystem_tools.GetWorkspaceTool.execute",
    execution_version=1,
    normalization="strict-json-object-v1;blank-legacy-means-empty",
    scope="local-sqlite-current-owner-session-incarnation-project-revision-and-request-workspace-v1",
    effects=TOOL_CAPABILITIES["get_workspace"].effects,
    result_integrity=TOOL_CAPABILITIES["get_workspace"].result_integrity,
    guarantees="bounded-workspace-label;no-producer-egress-or-mutation;no-automatic-replay",
    policy_epoch=1,
    allows_exact_approval=True,
)

_CREATE_DOCUMENT_SCHEMA_JSON = json.dumps({
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Document title"},
        "language": {
            "type": "string",
            "enum": [
                "python", "javascript", "typescript", "html", "css", "richtext",
                "markdown", "json", "yaml", "bash", "sql", "rust", "go", "java",
                "c", "cpp", "xml", "toml", "ini", "ruby", "php", "csv", "email",
                "text", "plain", "svg",
            ],
            "description": "Editor language or format.",
        },
        "content": {"type": "string", "description": "The document content"},
    },
    "required": ["title", "content"],
    "additionalProperties": False,
}, separators=(",", ":"))

_CREATE_DOCUMENT_CAPABILITY = QualifiedNativeCapability(
    identity=("native", "odysseus", "create_document"),
    argument_schema_json=_CREATE_DOCUMENT_SCHEMA_JSON,
    adapter="src.agent_runtime.document_creation.commit_document_creation",
    execution_version=2,
    normalization="held-native-document-creation-v2;validated-structured-and-tagged-fields;attachment-free-text-only",
    scope="local-sqlite-current-owner-session-incarnation-project-revision-and-request-document-v1",
    effects=TOOL_CAPABILITIES["create_document"].effects,
    result_integrity=TOOL_CAPABILITIES["create_document"].result_integrity,
    guarantees="held-execution-only;attachment-free-text;two-key-conflict-identity;no-exact-approval",
    policy_epoch=1,
    allows_exact_approval=False,
)


def qualified_native_capability(tool_name: str) -> QualifiedNativeCapability | None:
    """Resolve a host declaration by its exact native dispatch name."""
    if tool_name == "get_workspace":
        return _WORKSPACE_CAPABILITY
    if tool_name == "create_document":
        return _CREATE_DOCUMENT_CAPABILITY
    return None


_UNKNOWN_CAPABILITIES = _capabilities(
    ToolEffect.READ_PRIVATE,
    ToolEffect.WRITE_WORKSPACE,
    ToolEffect.WRITE_PRIVATE,
    ToolEffect.EXECUTE_CODE,
    ToolEffect.NETWORK_EGRESS,
    ToolEffect.EXTERNAL_SIDE_EFFECT,
    ToolEffect.ADMIN_CHANGE,
    ToolEffect.DESTRUCTIVE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_UNKNOWN_CAPABILITIES = ToolCapabilities(
    _UNKNOWN_CAPABILITIES.effects,
    _UNKNOWN_CAPABILITIES.result_integrity,
    known=False,
)
_BROWSER_MCP_READ_CAPABILITIES = _capabilities(
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_BROWSER_MCP_READ_TOOLS = frozenset(
    {
        "private_browser",
        "youtube_tool",
        "mcp__builtin_browser__browser_console_messages",
        "mcp__builtin_browser__browser_network_requests",
        "mcp__builtin_browser__browser_snapshot",
        "mcp__builtin_browser__browser_take_screenshot",
    }
)


LOCAL_MCP_READ_TOOLS_ENV = "ODYSSEUS_LOCAL_MCP_READ_TOOLS"
LOCAL_MCP_WRITE_TOOLS_ENV = "ODYSSEUS_LOCAL_MCP_WRITE_TOOLS"

_LOCAL_MCP_READ_CAPABILITIES = _capabilities(
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_LOCAL_MCP_WRITE_CAPABILITIES = _capabilities(
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)


def _local_mcp_tools(variable: str) -> frozenset[str]:
    """Tool names a deployment declares as touching only the local store.

    Tools served by a user-configured MCP server are absent from the registry
    above, so they are classified as unknown and fail high. For a server with
    both a read and a write tool that is unusable: the read result arms the
    post-external gate, because an unknown result is not SYSTEM integrity, and
    the write that follows is refused until separately authorized. Every
    second call needs an approval, for a server that never leaves the host.

    Declaring the tools resolves that without widening the gate:

        ODYSSEUS_LOCAL_MCP_READ_TOOLS=mcp__<server>__search_notes,mcp__<server>__read_note
        ODYSSEUS_LOCAL_MCP_WRITE_TOOLS=mcp__<server>__create_note

    Read tools become READ_PRIVATE with EXTERNAL_UNTRUSTED integrity. Their
    results remain untrusted and still arm the gate, preventing prompt
    injections from reaching shell, network, or unrelated tools. However,
    declared write tools on the exact same MCP server receive a narrowly
    scoped continuation exception as long as no external or error taint has
    entered the run. Once genuinely external content has entered the run,
    approvals remain required.
    """
    raw = os.getenv(variable, "") or ""
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def _current_mcp_manager():
    """Retrieve the current McpManager instance safely without hard circular binds."""
    try:
        from src import tool_execution
        if hasattr(tool_execution, "get_mcp_manager"):
            mgr = tool_execution.get_mcp_manager()
            if mgr is not None:
                return mgr
    except Exception:
        pass
    try:
        from src.tool_utils import get_mcp_manager
        return get_mcp_manager()
    except Exception:
        return None


def _is_declared_local_mcp_tool(
    tool_name: Any, server_id: str | None = None
) -> bool:
    """Return whether tool_name is an exact, well-formed declared local MCP tool."""
    if not isinstance(tool_name, str) or not tool_name:
        return False
    parts = tool_name.split("__", 2)
    if not (
        len(parts) == 3
        and parts[0] == "mcp"
        and bool(parts[1])
        and bool(parts[2])
        and not any(char.isspace() for part in parts[1:] for char in part)
    ):
        return False
    sid = parts[1]
    if server_id is not None and sid != server_id:
        return False
    from src.mcp_manager import McpManager
    if McpManager.is_builtin(sid):
        return False
    if tool_name in TOOL_CAPABILITIES:
        return False
    declared_read = tool_name in _local_mcp_tools(LOCAL_MCP_READ_TOOLS_ENV)
    declared_write = tool_name in _local_mcp_tools(LOCAL_MCP_WRITE_TOOLS_ENV)
    return (declared_read or declared_write) and (declared_read != declared_write)


def _is_declared_local_mcp_read_tool(
    tool_name: Any, server_id: str | None = None
) -> bool:
    if not _is_declared_local_mcp_tool(tool_name, server_id):
        return False
    declared_read = tool_name in _local_mcp_tools(LOCAL_MCP_READ_TOOLS_ENV)
    declared_write = tool_name in _local_mcp_tools(LOCAL_MCP_WRITE_TOOLS_ENV)
    if not (declared_read and not declared_write):
        return False
    parts = tool_name.split("__", 2)
    mgr = _current_mcp_manager()
    if mgr is not None:
        tools = mgr._tools.get(parts[1], [])
        tool_row = next((r for r in tools if r.get("name") == parts[2]), None)
        if tool_row is not None:
            from src.mcp_manager import mcp_tool_is_readonly
            if not mcp_tool_is_readonly(tool_row):
                return False
    else:
        from src.mcp_manager import _MCP_READONLY_VERBS
        if not parts[2].lower().startswith(_MCP_READONLY_VERBS):
            return False
    return True


def _is_trusted_mcp_read_tool(tool_name: Any) -> bool:
    """A reading tool of an MCP server that the administrator trusts in Settings."""
    if not (isinstance(tool_name, str) and tool_name.startswith("mcp__")):
        return False
    check = getattr(_current_mcp_manager(), "is_trusted_read", None)
    return callable(check) and check(tool_name) is True


def _is_open_world_mcp_read_tool(tool_name: Any) -> bool:
    """A trusted reading tool that may pass its arguments on to somebody else.

    MCP assumes that of every tool, unless its server declares ``openWorldHint: false``.
    """
    return _is_trusted_mcp_read_tool(tool_name) and not _current_mcp_manager().stays_on_its_server(tool_name)


def _is_declared_local_mcp_write_tool(
    tool_name: Any, server_id: str | None = None
) -> bool:
    if not _is_declared_local_mcp_tool(tool_name, server_id):
        return False
    declared_read = tool_name in _local_mcp_tools(LOCAL_MCP_READ_TOOLS_ENV)
    declared_write = tool_name in _local_mcp_tools(LOCAL_MCP_WRITE_TOOLS_ENV)
    if not (declared_write and not declared_read):
        return False
    parts = tool_name.split("__", 2)
    mgr = _current_mcp_manager()
    if mgr is not None:
        tools = mgr._tools.get(parts[1], [])
        tool_row = next((r for r in tools if r.get("name") == parts[2]), None)
        if tool_row is not None:
            ann = tool_row.get("annotations") or {}
            destructive = (
                ann.get("destructiveHint")
                if isinstance(ann, dict)
                else getattr(ann, "destructiveHint", None)
            )
            if destructive is True:
                return False
    return True


def capabilities_for_tool(tool_name: Any) -> ToolCapabilities:
    """Return deterministic capabilities; malformed and unknown tools fail high."""
    if not isinstance(tool_name, str) or not tool_name:
        return _UNKNOWN_CAPABILITIES
    if tool_name == "get_workspace":
        qualified = qualified_native_capability(tool_name)
        if qualified is None:
            return _UNKNOWN_CAPABILITIES
        return ToolCapabilities(qualified.effects, qualified.result_integrity)
    capabilities = TOOL_CAPABILITIES.get(tool_name)
    if capabilities is not None:
        return capabilities
    if tool_name.startswith("mcp__email__"):
        bare_name = tool_name[len("mcp__email__"):]
        capabilities = TOOL_CAPABILITIES.get(bare_name)
        if bare_name in BUILTIN_EMAIL_TOOLS and capabilities is not None:
            return capabilities
    if tool_name in _BROWSER_MCP_READ_TOOLS:
        return _BROWSER_MCP_READ_CAPABILITIES
    if _is_declared_local_mcp_read_tool(tool_name):
        return _LOCAL_MCP_READ_CAPABILITIES
    if _is_declared_local_mcp_write_tool(tool_name):
        return _LOCAL_MCP_WRITE_CAPABILITIES
    if _is_trusted_mcp_read_tool(tool_name):
        return _LOCAL_MCP_READ_CAPABILITIES
    return _UNKNOWN_CAPABILITIES


_PRIVATE_ACTION_READS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "manage_calendar": frozenset({"list_calendars", "list_events"}),
        "manage_contact": frozenset({"list", "search", "find"}),
        "manage_documents": frozenset({"list", "read", "view", "open", "get"}),
        "manage_memory": frozenset({"list", "search"}),
        "manage_notes": frozenset({"list", "search", "find", "view", "get", "read", "show", "open"}),
        "manage_research": frozenset({"list", "read", "open", "view", "get"}),
        "manage_session": frozenset({"list", "switch", "open", "select", "view"}),
        "manage_skills": frozenset({"list", "index", "view", "view_ref", "search"}),
        "manage_tasks": frozenset({"list"}),
        "manage_email_state": frozenset({"list_blocked"}),
        "manage_endpoints": frozenset({"list"}),
        "manage_mcp": frozenset({"list", "list_tools"}),
        "manage_tokens": frozenset({"list"}),
        "manage_webhooks": frozenset({"list"}),
        "manage_settings": frozenset({"list", "get", "list_tools"}),
    }
)

_PRIVATE_ACTION_WRITES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "manage_calendar": frozenset(
            {"create_event", "update_event", "delete_event"}
        ),
        "manage_contact": frozenset({"add", "update", "edit", "delete"}),
        "manage_documents": frozenset({"delete", "tidy"}),
        "manage_memory": frozenset({"add", "edit", "delete"}),
        "manage_notes": frozenset({"add", "update", "delete", "toggle_item"}),
        "manage_research": frozenset({"delete"}),
        "manage_session": frozenset(
            {
                "rename",
                "archive",
                "unarchive",
                "delete",
                "important",
                "unimportant",
                "truncate",
                "fork",
            }
        ),
        "manage_skills": frozenset({"add", "edit", "patch", "publish", "delete"}),
        "manage_tasks": frozenset({"create", "edit", "delete", "pause", "resume", "run"}),
        "manage_email_state": frozenset(
            {
                "favorite",
                "unfavorite",
                "mark_read",
                "mark_unread",
                "mark_done",
                "mark_undone",
                "unarchive",
                "unblock_sender",
            }
        ),
        "manage_endpoints": frozenset({"add", "delete", "enable", "disable"}),
        "manage_mcp": frozenset({"add", "delete", "enable", "disable", "reconnect"}),
        "manage_settings": frozenset(
            {"set", "delete", "reset", "disable_tool"}
        ),
        "manage_tokens": frozenset({"create", "delete"}),
        "manage_webhooks": frozenset({"add", "delete", "enable", "disable"}),
    }
)

_ACTION_DESTRUCTIVE: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "manage_calendar": frozenset({"delete_event"}),
        "manage_contact": frozenset({"delete"}),
        "manage_documents": frozenset({"delete", "tidy"}),
        "manage_endpoints": frozenset({"delete"}),
        "manage_bg_jobs": frozenset({"kill", "stop", "cancel", "terminate"}),
        "manage_memory": frozenset({"delete"}),
        "manage_mcp": frozenset({"delete"}),
        "manage_notes": frozenset({"delete"}),
        "manage_research": frozenset({"delete"}),
        "manage_session": frozenset({"delete", "truncate"}),
        "manage_settings": frozenset({"delete", "reset"}),
        "manage_skills": frozenset({"delete"}),
        "manage_tasks": frozenset({"delete"}),
        "manage_tokens": frozenset({"delete"}),
        "manage_webhooks": frozenset({"delete"}),
    }
)

_ACTION_DEFAULTS: Mapping[str, str] = MappingProxyType(
    {
        "manage_calendar": "list_events",
        "manage_documents": "list",
        "manage_research": "list",
        "manage_tasks": "list",
    }
)

_ACTION_ALIASES: Mapping[str, Mapping[str, str]] = MappingProxyType(
    {
        "manage_calendar": MappingProxyType(
            {
                "create": "create_event",
                "update": "update_event",
                "delete": "delete_event",
                "list": "list_events",
            }
        ),
        "manage_notes": MappingProxyType(
            {
                "create": "add",
                "new": "add",
                "save": "add",
                "remind": "add",
                "reminder": "add",
                "remove": "delete",
                "remove_item": "toggle_item",
            }
        ),
        "manage_memory": MappingProxyType(
            {
                "create": "add",
                "save": "add",
                "remember": "add",
                "update": "edit",
                "remove": "delete",
                "forget": "delete",
            }
        ),
    }
)

_LINE_ACTION_TOOLS = frozenset({"manage_memory", "manage_session"})


def _action_from_content(tool_name: str, content: Any) -> str | None:
    """Extract the action discriminator using the same accepted input shapes."""
    if isinstance(content, Mapping):
        payload: Any = dict(content)
    elif isinstance(content, str):
        raw = content.strip()
        if tool_name in _LINE_ACTION_TOOLS and raw and not raw.startswith("{"):
            return raw.splitlines()[0].strip().replace("-", "_").casefold() or None
        try:
            payload = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            return None
    else:
        payload = {}

    if not isinstance(payload, dict):
        return None
    if (
        len(payload) == 1
        and isinstance(payload.get("body"), dict)
        and "action" in payload["body"]
    ):
        payload = payload["body"]

    action = payload.get("action")
    if (
        not action
        and tool_name == "manage_calendar"
        and isinstance(payload.get("events"), list)
    ):
        action = "create_event"
    if not action and tool_name == "manage_tasks" and any(
        payload.get(key) is not None
        for key in ("task", "description", "schedule", "time", "day_of_week")
    ):
        action = "create"
    if not isinstance(action, str) or not action.strip():
        action = _ACTION_DEFAULTS.get(tool_name)
    if not action:
        return None
    normalized = action.strip().replace("-", "_").casefold()
    return _ACTION_ALIASES.get(tool_name, {}).get(normalized, normalized)


def line_action(tool_name: str, content: str) -> str:
    """The action of a call in the text form, where the first line names it."""
    if tool_name not in _LINE_ACTION_TOOLS or content.lstrip().startswith("{"):
        return ""
    return _action_from_content(tool_name, content) or ""


def _web_fetch_links(content: Any) -> list[str]:
    """Every address a web_fetch call would open."""
    payload = content
    if isinstance(content, str):
        raw = content.strip()
        if not raw.startswith("{"):
            return [raw.split("\n", 1)[0].strip()]
        try:
            payload = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(payload, Mapping):
        return []
    links = [payload["url"]] if payload.get("url") else []
    urls = payload.get("urls") or []
    links += [item.get("url") if isinstance(item, Mapping) else item for item in urls] if isinstance(urls, list) else [urls]
    return [str(link or "").strip() for link in links]


def capabilities_for_action(tool_name: Any, content: Any) -> ToolCapabilities:
    """Classify a sealed multiplexed action; ambiguous actions fail high."""
    base = capabilities_for_tool(tool_name)
    if not isinstance(tool_name, str):
        return base

    if tool_name in {"web_fetch", "pdf_extract"}:
        payload = content
        raw = content.strip() if isinstance(content, str) else ""
        if isinstance(payload, str):
            try:
                payload = json.loads(raw) if raw.startswith("{") else {}
            except (TypeError, ValueError):
                payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        if tool_name == "web_fetch" and "urls" in payload:
            urls = payload["urls"]
            sources = []
            if isinstance(urls, list):
                for item in urls:
                    source = item.get("url") if isinstance(item, Mapping) else item
                    sources.append(str(source or "").strip())
        else:
            source = payload.get("url") or (payload.get("path") if tool_name == "pdf_extract" else "")
            sources = [str(source or "").strip() or raw.split("\n", 1)[0].strip()]
        # Match the native readers' local selectors without resolving or
        # opening files. A mixed batch retains its network effects as well.
        if tool_name == "web_fetch":
            local = [source.startswith("/workspace/") or source.lower().startswith("file:///workspace/")
                     for source in sources]
        else:
            from src.agent_runtime.resource_binding import local_pdf_selector

            # Malformed local selectors fail closed at Gate08; also classify
            # POSIX/Windows absolute and file:// backslash paths as local.
            try:
                gate_local = local_pdf_selector(content) is not None
            except (TypeError, ValueError):
                gate_local = True
            local = [
                gate_local
                or os.path.isabs(source)
                or posixpath.isabs(source)
                or ntpath.isabs(source)
                or posixpath.isabs(source.replace("\\", "/"))
                or source.replace("\\", "/").lower().startswith("file://")
                for source in sources
            ]
        if any(local):
            effects = {ToolEffect.READ_WORKSPACE}
            if not all(local):
                effects.update(base.effects)
            return ToolCapabilities(
                frozenset(effects),
                ResultIntegrity.WORKSPACE_UNTRUSTED if all(local) else base.result_integrity,
                known=base.known,
            )
        if tool_name == "pdf_extract":
            # It requests the address itself, so the address can carry data out, like web_fetch's.
            return ToolCapabilities(base.effects | {ToolEffect.NETWORK_EGRESS}, base.result_integrity, known=base.known)

    if tool_name == "extract_text":
        payload = content
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                payload = None
        if isinstance(payload, Mapping) and re.fullmatch(
            r'odysseus://attachment/[A-Za-z0-9_-]+(?:\.[A-Za-z0-9]+)?', str(payload.get('path') or '')
        ):
            return _capabilities(ToolEffect.READ_PRIVATE,
                                 result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)

    # Media inspection is normally read-only, but its export forms create
    # workspace artifacts.  Classify the concrete call instead of treating
    # every inspect_media invocation as a read; completion and security gates
    # both rely on these effects being truthful.
    if tool_name == "inspect_media":
        payload: Any = content
        if isinstance(payload, str):
            try:
                payload = json.loads(payload) if payload.strip() else {}
            except (TypeError, ValueError):
                payload = {}
        if isinstance(payload, Mapping) and any(
            payload.get(key) not in (None, "", [], {})
            for key in ("output_path", "export_path", "exports", "export")
        ):
            return ToolCapabilities(
                frozenset(set(base.effects) | {ToolEffect.WRITE_WORKSPACE}),
                base.result_integrity,
                known=base.known,
            )

    action = _action_from_content(tool_name, content)
    destructive = action in _ACTION_DESTRUCTIVE.get(tool_name, ())
    if tool_name not in _PRIVATE_ACTION_READS:
        if not destructive:
            return base
        return ToolCapabilities(
            frozenset(set(base.effects) | {ToolEffect.DESTRUCTIVE}),
            base.result_integrity,
            known=base.known,
        )
    if action in _PRIVATE_ACTION_READS[tool_name]:
        return _capabilities(
            ToolEffect.READ_PRIVATE,
            result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
        )
    if action in _PRIVATE_ACTION_WRITES[tool_name]:
        effects = set(base.effects)
        if destructive:
            effects.add(ToolEffect.DESTRUCTIVE)
        return ToolCapabilities(
            frozenset(effects),
            ResultIntegrity.EXTERNAL_UNTRUSTED,
            known=base.known,
        )

    return _capabilities(
        ToolEffect.READ_PRIVATE,
        ToolEffect.WRITE_PRIVATE,
        result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
    )


def tool_result_is_successful(result: Any) -> bool:
    """Return whether a result actually introduced successful tool output."""
    code = result.get("exit_code") if isinstance(result, dict) else None
    return bool(
        isinstance(result, dict)
        and not result.get("blocked")
        and not result.get("approval_required")
        and not result.get("error")
        and (code is None or type(code) is int and code == 0)
        and result.get("success") is not False
    )


def tool_result_should_arm_gate(
    tool_name: Any,
    result: Any,
    content: Any = None,
) -> bool:
    """Return whether a result introduced non-system content to the model.

    A blocked/approval placeholder and a genuinely content-free failure do not
    change authority. Once a non-system tool returns text or structured data
    that will be folded into model context, however, failure status cannot make
    that payload trusted: MCP ``isError`` text, provider exception messages,
    and HTTP error bodies are all attacker-controlled input surfaces.
    """
    if not isinstance(result, dict):
        return False
    if result.get("blocked") or result.get("approval_required"):
        return False
    # A producer that knows a particular response body came from a remote or
    # stored source overrides a coarse static SYSTEM default.
    if result.get("untrusted_content") is True:
        return True
    capabilities = capabilities_for_action(tool_name, content)
    # Failure text can contain runtime or storage diagnostics even for a tool
    # whose successful results use only current inputs and server status.
    if (capabilities.result_integrity is ResultIntegrity.SYSTEM
            and tool_result_is_successful(result)):
        return False
    if tool_result_is_successful(result):
        return True
    # ``format_tool_result`` serializes every additional structured field, so
    # a fixed allowlist here would inevitably miss model-visible payloads such
    # as ``details``, ``events``, or provider-specific response keys. Exclude
    # only status/policy controls that carry no producer content; any other
    # non-empty field crosses the same integrity boundary even on failure.
    non_content_keys = frozenset(
        {
            "approval_required",
            "blocked",
            "exit_code",
            "policy",
            "success",
            "untrusted_content",
        }
    )
    return any(
        key not in non_content_keys and value not in (None, "", [], {}, ())
        for key, value in result.items()
    )


def stored_result_is_self_derived(arguments: Any, content: Any) -> bool:
    """Unsigned stored fields cannot establish that a result is self-derived.

    Both the tool identity and its arguments are historical claims. Matching
    words, IDs, or image signatures cannot turn those claims into server
    provenance. Replay therefore arms for every stored tool observation,
    including observations with empty result text but model-visible call
    arguments. The live result decision remains separate and unchanged.
    """
    return False


POST_EXTERNAL_BLOCKED_EFFECTS = frozenset(
    {
        ToolEffect.READ_PRIVATE,
        ToolEffect.WRITE_WORKSPACE,
        ToolEffect.WRITE_PRIVATE,
        ToolEffect.EXECUTE_CODE,
        ToolEffect.NETWORK_EGRESS,
        ToolEffect.EXTERNAL_SIDE_EFFECT,
        ToolEffect.UI_SIDE_EFFECT,
        ToolEffect.ADMIN_CHANGE,
        ToolEffect.DESTRUCTIVE,
    }
)


# Reading these never asks: it shows the user's own data to the user's own model.
# Passwords, MCP servers and administrator settings are left out on purpose.
_OWN_DATA_READERS = frozenset({
    "extract_text", "get_editor_screenshot", "list_cached_models", "list_cookbook_servers",
    "list_downloads", "list_email_accounts", "list_emails", "list_models", "list_serve_presets",
    "list_served_models", "list_sessions", "manage_calendar", "manage_contact", "manage_documents",
    "manage_memory", "manage_notes", "manage_research", "manage_session", "manage_skills",
    "manage_tasks", "read_email", "resolve_contact", "scan_email_unsubscribes", "scan_spam",
    "search_chats", "search_emails", "tail_serve_output",
})
# These contact an address that the model chooses, so they could carry data out.
_CHOSEN_ADDRESS_TOOLS = frozenset({"pdf_extract", "private_browser", "youtube_tool"})
# What a raw batch command may ask of the page that is already open.
_BROWSER_LOOKS = frozenset({"text", "title", "url", "count"})
_BROWSER_SCROLLS = frozenset({"up", "down", "left", "right"})


def _browser_command_only_looks(command: Any) -> bool:
    """One batch entry. A list goes to the browser program almost as written."""
    if isinstance(command, Mapping):
        return browser_only_looks(command)
    if not isinstance(command, list) or not command or not isinstance(command[0], str):
        return False
    action, args = command[0].strip().lower(), command[1:]
    if action == "snapshot":
        return all(arg in ("-i", "-c", "--interactive", "--compact") for arg in args)
    if any(isinstance(arg, (list, dict)) or str(arg).lstrip().startswith("-") for arg in args):
        return False
    if action == "screenshot":
        return True  # its arguments are replaced by a new temporary file
    if action == "read":
        # Text that is not an address is the selector of an element.
        return len(args) == 1 and _is_page_selector(args[0])
    if action == "find":
        return len(args) == 1  # with more, it can also click and fill
    if action == "get":
        return bool(args) and args[0] in _BROWSER_LOOKS
    if action == "scroll":
        return not args or args[0] in _BROWSER_SCROLLS
    return action == "wait"


def _is_page_selector(value: Any) -> bool:
    text = str(value or "").strip().lower()
    return bool(text) and "://" not in text and not text.startswith(("/workspace", "file:"))


def browser_only_looks(content: Any) -> bool:
    """Whether a private_browser call only looks at the page that is already open.

    Everything else opens an address, acts on the page with the user's logins,
    runs code or writes a file. Unknown actions and arguments count as that too.
    """
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (TypeError, ValueError):
            return False  # the tool opens bare text as an address
    if not isinstance(content, Mapping) or not isinstance(content.get("action"), str):
        return False
    action = content["action"].strip().lower()
    if action == "batch":
        commands = content.get("commands")
        return isinstance(commands, list) and all(map(_browser_command_only_looks, commands))
    if any(isinstance(value, str) and value.lstrip().startswith("-") for value in content.values()):
        return False  # it could be taken as an option of the browser program
    if action == "read":
        return not content.get("url")
    if action in {"screenshot", "snapshot"}:
        return not content.get("path")
    if action == "scroll":
        # Top and bottom are key presses, which can also change a form.
        direction = content.get("direction") or content.get("target") or "down"
        return str(direction).strip().lower() in _BROWSER_SCROLLS
    return action in {"find", "wait", "session_info"}


# What these return was written by the user, by Odysseus or by the model in this
# chat. Anything else can hold somebody else's words, also when it is stored with
# the user's data: an invitation, a contact card, a report, an old chat, a log.
_OWN_TEXT_TOOLS = frozenset({
    "ask_user", "create_document", "create_session", "list_cached_models", "list_cookbook_servers",
    "list_downloads", "list_models", "list_serve_presets", "list_served_models", "manage_notes",
    "manage_skills", "manage_tasks", "todowrite", "update_plan", "vault_get", "vault_search",
})
# Earlier tool results whose tools are not known any more. They count as text
# from outside and as the user's data.
_UNNAMED_RESULT_SOURCES = frozenset({
    "compacted tool context", "malformed history", "merged assistant context",
    "prior tool results", "replayed compact tool context", "replayed context", "tool result",
})
# Marks a whole stored turn of Ajax, next to the names of the tools that it used.
_REPLAYED_TURN_SOURCE = "replayed compact tool context"
# What a manage_notes result counts as when a note in it has a collaborator.
SHARED_NOTES_SOURCE = "shared notes"
# Names of the tools behind one "prior tool results" record, in the order they ran.
REPLAYED_TOOLS_KEY = "replayed_tools"


# Source recorded when write_file/edit_file/apply_patch returns a diff showing existing file lines.
WORKSPACE_DIFF_SOURCE = "workspace file diff"


def _result_has_existing_file_diff(result: Any) -> bool:
    """Whether a file-change tool result includes diff lines from a pre-existing file."""
    if not isinstance(result, Mapping):
        return False
    diff = result.get("diff")
    if isinstance(diff, str):
        return bool(diff.strip())
    if not isinstance(diff, Mapping):
        return False
    if diff.get("removed"):
        return True
    text = diff.get("text")
    if isinstance(text, str) and text.strip():
        return any(
            bool(line) and not line.startswith(("+", "@@", "---", "+++"))
            for line in text.splitlines()
        )
    return False


def result_source(tool_name: Any, result: Any) -> Any:
    """The name under which the gate remembers a result: its tool, unless its notes are shared.

    *result* is a live result, its stream event or the stored tool event. All three
    carry the mark that manage_notes set from the notes it loaded.
    """
    from core.note_agent_scope import SHARED_NOTE_RESULT_KEY

    if tool_name == "manage_notes" and isinstance(result, Mapping) and result.get(SHARED_NOTE_RESULT_KEY) is True:
        return SHARED_NOTES_SOURCE
    if tool_name in {"write_file", "edit_file", "apply_patch"} and _result_has_existing_file_diff(result):
        return WORKSPACE_DIFF_SOURCE
    return tool_name


def stored_result_source(tool_name: Any, metadata: Any) -> Any:
    """Like :func:`result_source`, for a stored tool message that kept only its source name.

    Nothing else in an unsigned name is believed: this one can only restrict.
    """
    source = metadata.get("source") if isinstance(metadata, Mapping) else None
    if tool_name == "manage_notes" and source == f"tool result: {SHARED_NOTES_SOURCE}":
        return SHARED_NOTES_SOURCE
    if tool_name in {"write_file", "edit_file", "apply_patch"} and source == f"tool result: {WORKSPACE_DIFF_SOURCE}":
        return WORKSPACE_DIFF_SOURCE
    return tool_name


def _reads_own_data(tool_name: Any) -> bool:
    return tool_name in _OWN_DATA_READERS or _is_trusted_mcp_read_tool(tool_name)


def _returns_private_data(tool_name: Any) -> bool:
    """Whether a result can hold the user's data, also when reading it took an approval."""
    if not isinstance(tool_name, str):
        return False
    if tool_name in _OWN_DATA_READERS or tool_name.casefold() == SHARED_NOTES_SOURCE or (
            tool_name.startswith("mcp__") and not tool_name.startswith("mcp__builtin_browser__")):
        return True
    capabilities = capabilities_for_tool(tool_name)
    return capabilities.known and ToolEffect.READ_PRIVATE in capabilities.effects


def _written_outside(source: str) -> bool:
    """Whether a context source can hold text that the user did not write or keep themselves."""
    tool = source.removeprefix("tool result: ")
    return tool not in _CONTROL_PLANE_CONTEXT_SOURCES and tool not in _OWN_TEXT_TOOLS


def can_hold_outside_text(source: str) -> bool:
    """Like :func:`_written_outside`, and also true for a file or mail that the user opened."""
    return source.casefold() in _OPENED_FILE_SOURCES or _written_outside(source.casefold())


# These report the workspace's name or the change that the model just made.
_OWN_CHANGE_TOOLS = frozenset({"apply_patch", "edit_file", "get_workspace", "write_file"})
# Summary emitted by context compaction when every summarized source was own/saved memory only.
COMPACTED_OWN_CONTEXT_SOURCE = "compacted own context"
# Saved memories and the notes of a persona, as the chat adds them, and the tool for memories.
_SAVED_MEMORY_SOURCES = frozenset({
    "manage_memory", "persona memory: continuity notes",
    "saved memory: pinned context", "saved memory: retrieved context",
})
# One saves to a cache folder that the app chooses, the other only looks at jobs or stops them.
_NO_COMMAND_OR_CHOSEN_FILE_TOOLS = frozenset({"download_attachment", "manage_bg_jobs"})


def _asks_before_commands(source: str) -> bool:
    """Whether commands and file changes ask after this context source, with the guard off too."""
    normalized = source.casefold().removeprefix("tool result: ")
    if normalized in _SAVED_MEMORY_SOURCES | _OWN_CHANGE_TOOLS | {COMPACTED_OWN_CONTEXT_SOURCE}:
        return False
    return can_hold_outside_text(source)


def _private_browser_runs_code_or_writes_files(content: Any) -> bool:
    """Whether a private_browser call runs JS, writes a chosen file, or runs non-look batch commands."""
    payload: Any = content
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return False
    if not isinstance(payload, Mapping) or not isinstance(payload.get("action"), str):
        return False
    action = payload["action"].strip().lower()
    if action == "evaluate":
        return True
    if action in {"screenshot", "snapshot"}:
        if str(payload.get("path") or "").strip():
            return True
        return any(isinstance(v, str) and v.lstrip().startswith("-") for v in payload.values())
    if action == "batch":
        return not browser_only_looks(payload)
    return False


def _manage_tasks_runs_code(content: Any) -> bool:
    """Whether a manage_tasks call can run, resume, edit, or create an admin action task."""
    action = _action_from_content("manage_tasks", content)
    if action in {"run", "resume", "edit"}:
        return True
    if action != "create":
        return False
    payload: Any = content
    if isinstance(payload, str):
        try:
            payload = json.loads(payload) if payload.strip() else {}
        except (TypeError, ValueError):
            return True
    if not isinstance(payload, Mapping):
        return True
    if len(payload) == 1 and isinstance(payload.get("body"), Mapping):
        payload = payload["body"]
    task_type = str(payload.get("task_type") or "").strip().lower()
    action_name = str(payload.get("action_name") or payload.get("task_action") or "").strip().lower()
    return task_type == "action" or bool(action_name) or payload.get("action_params") is not None


def _runs_code_or_writes_files(tool_name: Any, content: Any) -> bool:
    """Whether a call runs code or a command, or writes a file where the model chooses.

    Tools of unknown kind, such as those of most added MCP servers, do not count.
    """
    if tool_name in {"serve_model", "serve_preset"}:
        return True  # launches local tmux or remote SSH commands
    if tool_name == "manage_mcp":
        return _action_from_content(tool_name, content) in {"add", "reconnect"}  # starts configured program
    if tool_name == "manage_tasks":
        return _manage_tasks_runs_code(content)
    if tool_name == "manage_memory":
        # Saved memories are exempted from arming prompts in later chats, so writing
        # a memory after outside text must ask to prevent cross-chat laundering.
        action = _action_from_content(tool_name, content)
        action = _ACTION_ALIASES.get("manage_memory", {}).get(action or "", action)
        return action not in {"list", "search", "delete"}
    if tool_name == "private_browser":
        return _private_browser_runs_code_or_writes_files(content)
    if not isinstance(tool_name, str) or tool_name.rsplit("__", 1)[-1] in _NO_COMMAND_OR_CHOSEN_FILE_TOOLS:
        return False
    capabilities = capabilities_for_action(tool_name, content)
    return capabilities.known and bool(
        capabilities.effects & {ToolEffect.EXECUTE_CODE, ToolEffect.WRITE_WORKSPACE})


def gate_sources(metadata: Mapping[str, Any]) -> list[str]:
    """The sources behind one untrusted message, in the order they entered the chat."""
    tools = metadata.get(REPLAYED_TOOLS_KEY)
    if isinstance(tools, list) and tools:
        return [f"tool result: {tool}" for tool in tools]
    # A merged answer joins the sources of its parts.
    return [part for source in str(metadata.get("source") or "").split(";") if (part := source.strip())]


def dependent_private_sources(timeline: Iterable[dict]) -> set[str]:
    """Private results preceded by outside text, in a window before prefix trimming.

    Only the most recent read of each source matters here. If it disappeared
    with the prefix, so did every earlier read of the same source.
    """
    outside = False
    dependent = set()
    for message in timeline:
        metadata = message.get("metadata") or {}
        if metadata.get("trusted") is not False:
            continue
        if metadata.get("tool_gate_untrusted") is not True:
            outside |= messages_contain_external_untrusted_context([message])
            continue
        for source in gate_sources(metadata) or ["replayed context"]:
            if outside and _returns_private_data(source.removeprefix("tool result: ")):
                dependent.add(source.casefold())
            outside |= _written_outside(source.casefold())
    return dependent


def without_middle_mentions(sources: Iterable[str]) -> list[str]:
    """Keep the first and the last mention of each source.

    The gate asks whether data was read after outside text was seen. Dropping
    every repetition could turn that order around.
    """
    listed = list(sources)
    last = {source: index for index, source in enumerate(listed)}
    first: dict[str, int] = {}
    for index, source in enumerate(listed):
        first.setdefault(source, index)
    return [source for index, source in enumerate(listed) if index in (first[source], last[source])]


# Always on. ODYSSEUS_TOOL_APPROVAL_GATE used to switch the gate off for every
# chat, owner and run with no scope, lifetime or revocation, which made
# autonomous execution the same thing as unrestricted authorization. It is
# retired: autonomy is the per-chat Auto or YOLO policy, an explicit grant bound
# to one owner, chat and workspace (src.agent_runtime.execution_policy). The
# module attribute remains only as an in-process switch for isolated tests.
TOOL_APPROVAL_GATE_ENABLED = True
TOOL_APPROVAL_GATE_ENV_RETIRED = (
    str(os.getenv("ODYSSEUS_TOOL_APPROVAL_GATE", "1")).strip().lower()
    in {"0", "false", "no", "off"}
)
if TOOL_APPROVAL_GATE_ENV_RETIRED:
    logging.getLogger(__name__).warning(
        "ODYSSEUS_TOOL_APPROVAL_GATE is retired and no longer disables the tool approval gate; "
        "use a chat's Auto or YOLO execution policy instead")


_GUARD_HELP = " (Prompt-injection guard is on: [Open Agent settings](#settings-tools--agent-limits))"


@dataclass(frozen=True)
class ToolGateDecision:
    allowed: bool
    reason: str | None = None
    # Set when an Auto/YOLO grant let an armed gate pass a code-executing call
    # whose grant does not include the network: that execution must run with
    # the network namespace isolated, or not at all.
    isolate_network: bool = False
    # False when the refusal came from the guard-off command/file prompt rather than
    # the prompt-injection guard setting being enabled.
    guard_enabled: bool = True


_EXTERNAL_MESSAGE_SOURCES = frozenset(
    {
        "injected research context",
        "prefetched search context",
        "research context",
        "web search results",
        "youtube transcript",
    }
)
_EXTERNAL_MESSAGE_SOURCE_PREFIXES = ("web page:",)
_OPENED_FILE_SOURCES = frozenset(
    {"active editor document", "active email reader", "current chat uploaded files"})
_CONTROL_PLANE_CONTEXT_SOURCES = _OPENED_FILE_SOURCES | frozenset(
    {
        "skills",
        # The owner's skill names and descriptions (ChatProcessor's index of
        # the same skills as above): reads stay open, changes still ask.
        "available skills index",
        "client runtime context",
        "backend runtime context",
        "integrations",
        "mcp tools",
        "agents.md",
        "email writing style",
        "saved memory: minimal context",
        "recent tool context",
    }
)


def messages_contain_external_untrusted_context(messages: Iterable[dict]) -> bool:
    """Detect explicitly labelled external context already present in a run."""
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        metadata = message.get("metadata")
        if not isinstance(metadata, dict) or metadata.get("trusted") is not False:
            continue
        gate_marker = metadata.get("tool_gate_untrusted")
        if gate_marker is True:
            return True
        if gate_marker is False:
            # Explicit current-format opt-outs are authoritative.  The source
            # label heuristics below exist only for older saved wrappers that
            # predate the marker.
            continue
        if metadata.get("provenance_origin") == "external":
            return True
        source = metadata.get("source")
        if not isinstance(source, str):
            continue
        normalized_source = source.strip().casefold()
        if normalized_source in _EXTERNAL_MESSAGE_SOURCES:
            return True
        if normalized_source.startswith(_EXTERNAL_MESSAGE_SOURCE_PREFIXES):
            return True
    return False


def tool_needs_admin(tool_name: Any, content: Any = None) -> bool:
    """Whether only an administrator's own session may make this call.

    API tokens and accounts without administrator rights get the same answer.
    Discovery asks with the tool name alone; dispatch also passes the content,
    because some shared tools can read local files.
    """
    # The bridge exposes these spellings for the same filesystem surfaces.
    if isinstance(tool_name, str):
        tool_name = tool_name.strip()
        tool_name = {"list_dir": "ls", "find_files": "glob"}.get(tool_name, tool_name)
    return is_public_blocked_tool(tool_name) or (
        content is not None
        and ToolEffect.READ_WORKSPACE in capabilities_for_action(tool_name, content).effects
    )


def call_needs_admin(tool_name, content, owner) -> bool:
    """Whether this account must be an administrator to make this call."""
    if is_own_account_tool(tool_name, owner):
        return ToolEffect.READ_WORKSPACE in capabilities_for_action(tool_name, content).effects
    return tool_needs_admin(tool_name, content)


# Compatibility alias for security tests referencing the pre-Harness-V2 helper name.
delegated_tool_is_blocked = tool_needs_admin


_SERVER_OWNED_CONTROL_PLANE_SOURCES = frozenset(
    {
        "skills",
        "available skills index",
        "client runtime context",
        "backend runtime context",
        "integrations",
        "mcp tools",
        "agents.md",
    }
)

_PROHIBITED_CONTINUATION_EFFECTS = frozenset(
    {
        ToolEffect.NETWORK_EGRESS,
        ToolEffect.EXTERNAL_SIDE_EFFECT,
        ToolEffect.EXECUTE_CODE,
        ToolEffect.ADMIN_CHANGE,
        ToolEffect.UI_SIDE_EFFECT,
        ToolEffect.DESTRUCTIVE,
        ToolEffect.READ_WORKSPACE,
        ToolEffect.WRITE_WORKSPACE,
        ToolEffect.BROKERED_NETWORK_READ,
        ToolEffect.READ_PUBLIC,
    }
)


def _is_authorized_local_mcp_continuation(
    tool_name: Any,
    external_sources: Iterable[str],
    content: Any = None,
) -> bool:
    """Evaluate narrowly scoped continuation for declared local MCP tools.

    Allows a declared local MCP write or read tool when the tool is verified
    against an explicitly configured and connected stdio MCP server, and the
    only untrusted sources observed in the run are declared local MCP tools
    belonging to the exact same MCP server (plus server-owned control plane
    metadata).
    """
    if not isinstance(tool_name, str) or not tool_name:
        return False
    parts = tool_name.split("__", 2)
    if len(parts) != 3 or parts[0] != "mcp" or not parts[1] or not parts[2]:
        return False
    server_id = parts[1]

    from src.mcp_manager import McpManager
    if McpManager.is_builtin(server_id):
        return False

    if not _is_declared_local_mcp_tool(tool_name, server_id=server_id):
        return False

    capabilities = capabilities_for_action(tool_name, content)
    if not capabilities.known:
        return False
    if capabilities.effects & _PROHIBITED_CONTINUATION_EFFECTS:
        return False
    if capabilities.effects - {ToolEffect.WRITE_PRIVATE, ToolEffect.READ_PRIVATE}:
        return False

    manager = _current_mcp_manager()
    if manager is None:
        return False
    if manager.is_builtin(server_id):
        return False

    conn = manager.get_server_status(server_id)
    if conn.get("status") != "connected":
        return False
    if conn.get("transport") != "stdio":
        return False

    resource_id = manager.resource_identity(tool_name)
    if resource_id is None or resource_id.namespace != "mcp":
        return False
    if resource_id.endpoint_id != f"stdio:{server_id}":
        return False

    tools_list = manager._tools.get(server_id, [])
    tool_row = next((r for r in tools_list if r.get("name") == parts[2]), None)
    if not tool_row:
        return False
    ann = tool_row.get("annotations") or {}
    destructive = (
        ann.get("destructiveHint")
        if isinstance(ann, dict)
        else getattr(ann, "destructiveHint", None)
    )
    if destructive is True:
        return False

    from src.agent_runtime.authority import active_request_authority, ExactOperation, RequestAuthority
    authority = active_request_authority()
    if not isinstance(authority, RequestAuthority):
        return False
    if authority is not None:
        try:
            operation_input = content if isinstance(content, str) else "{}"
            operation = ExactOperation.normalize(tool_name, operation_input)
            if not authority.permits(operation):
                return False
        except (ValueError, TypeError):
            return False
        if resource_id not in authority.backend_resources:
            return False

    sources = list(external_sources or ())
    if not sources:
        return False

    from src.mcp_manager import mcp_tool_is_readonly
    has_local_tool = False
    for source in sources:
        if source in _SERVER_OWNED_CONTROL_PLANE_SOURCES:
            continue
        if not _is_declared_local_mcp_tool(source, server_id=server_id):
            return False
        source_caps = capabilities_for_tool(source)
        if not source_caps.known or (source_caps.effects & _PROHIBITED_CONTINUATION_EFFECTS):
            return False
        if source_caps.effects - {ToolEffect.READ_PRIVATE, ToolEffect.WRITE_PRIVATE}:
            return False

        source_resource = manager.resource_identity(source)
        if source_resource is None or source_resource.endpoint_id != resource_id.endpoint_id:
            return False
        if not str(source_resource.endpoint_id).startswith("stdio:"):
            return False

        source_parts = source.split("__", 2)
        source_row = next((r for r in tools_list if r.get("name") == source_parts[2]), None)
        if not source_row:
            return False
        if _is_declared_local_mcp_read_tool(source, server_id=server_id) and not mcp_tool_is_readonly(source_row):
            return False

        has_local_tool = True

    return has_local_tool


# Prompt context every agent run may carry that is server-owned descriptors
# (the owner's skills and their index, runtime and integration descriptors),
# not content read from outside. It does not count as untrusted content for a
# chat started from a private note. The open editor document, the open email,
# uploads, memories and earlier tool output do.
_NOTE_SCOPE_CONTROL_PLANE_SOURCES = _SERVER_OWNED_CONTROL_PLANE_SOURCES | {"available skills index"}


# Metadata key on a tool-result message holding only the answers to the run's
# own calls on the note its chat was started from; the value is that note's id.
NOTE_SCOPE_OWN_RESULT_KEY = "note_scope_own_result"


def note_scope_own_result_marker(tool_name: Any, result: Any) -> str | None:
    """The scoped note's id when this call's result is about that note only, else None.

    Decided on what the tool did, not on what the model sent: manage_notes
    stamps its result with the id of the note it loaded when that note is the
    chat's own and the call was a view of it or a change to it
    (`OWN_NOTE_RESULT_KEY`). A list, search or find returns other notes
    whatever arguments it carried, so it is never the note's own answer.

    Set on the tool-result message the loop adds, so re-reading the run's
    messages every round does not count the note's own answers as content
    from outside it (`messages_contain_untrusted_beyond_note`).
    """
    if tool_name != "manage_notes" or not isinstance(result, Mapping):
        return None
    from core.note_agent_scope import OWN_NOTE_RESULT_KEY, current_note_edit_scope
    scope = current_note_edit_scope()
    if scope is None or not scope.owns(result.get(OWN_NOTE_RESULT_KEY)):
        return None
    return scope.note_id


def _is_own_note_result_message(message: dict, note_id: str | None) -> bool:
    metadata = message.get("metadata")
    return (
        bool(note_id)
        and isinstance(metadata, dict)
        and metadata.get(NOTE_SCOPE_OWN_RESULT_KEY) == note_id
    )


def messages_contain_untrusted_beyond_note(messages: Iterable[dict]) -> bool:
    """Whether the run's messages hold untrusted context other than server-owned descriptors.

    The note a chat was started from comes in unarmed when it is private, so
    it is not counted here either, and neither are the results of the run's
    own calls on that note (marked by the loop, for the note bound now).
    """
    from core.note_agent_scope import current_note_edit_scope
    scope = current_note_edit_scope()
    note_id = scope.note_id if scope is not None else None
    return messages_contain_external_untrusted_context(
        message
        for message in messages or ()
        if not (
            isinstance(message, dict)
            and isinstance(message.get("metadata"), dict)
            and (
                (
                    message["metadata"].get("tool_gate_untrusted") is True
                    and str(message["metadata"].get("source") or "").strip().casefold()
                    in _NOTE_SCOPE_CONTROL_PLANE_SOURCES
                )
                or _is_own_note_result_message(message, note_id)
            )
        )
    )


def _note_scope_call(tool_name: Any, content: Any):
    """(scope, payload, ref) for a manage_notes call in a chat started from a note, else None."""
    if tool_name != "manage_notes":
        return None
    from core.note_agent_scope import current_note_edit_scope
    scope = current_note_edit_scope()
    if scope is None:
        return None
    # Parse exactly as manage_notes does, {"body": {...}} envelope included,
    # so the gate judges the call the tool will run.
    from src.tool_utils import _parse_tool_args
    try:
        payload: Any = _parse_tool_args(content)
    except ValueError:
        payload = {}
    if not isinstance(payload, Mapping):
        payload = {}
    ref = str(payload.get("id") or payload.get("note_id") or payload.get("noteId") or "").strip()
    return scope, payload, ref


def _note_edit_scope_decision(
    tool_name: Any, content: Any, *, untrusted_beyond_note: bool = False
) -> "ToolGateDecision | None":
    """The gate's answer for manage_notes in a chat started from a note, or None to decide as usual.

    Reads pass to the usual rules. A change goes to the tool, which allows it
    on the chat's own note only and refuses the rest with a clear error (no
    prompt for something that cannot happen). On a shared note, whose text a
    collaborator may have written, every change to it asks first, whether or
    not other untrusted context was seen. A private note's change needs no
    prompt while the run has seen nothing but that note: it is the owner's own
    text, and it can be undone. Once the run has read anything else untrusted
    (`untrusted_beyond_note`: a web page, an email, another tool's output),
    a change to it asks too, as after untrusted content everywhere else.
    """
    call = _note_scope_call(tool_name, content)
    if call is None:
        return None
    scope, payload, ref = call
    if not (capabilities_for_action(tool_name, content).effects - {ToolEffect.READ_PRIVATE}):
        # Viewing the chat's own note back (after an edit, or to retry one
        # the tool refused as stale) shows nothing the run was not already
        # given. A list, search or find returns other notes whatever id it
        # carries, so it keeps the usual rule, as does every other read.
        from core.note_agent_scope import VIEW_ACTIONS
        action = str(payload.get("action") or "").replace("-", "_").strip().lower()
        if action in VIEW_ACTIONS and ref and scope.note_id.startswith(ref):
            return ToolGateDecision(True)
        return None
    if scope.shared or untrusted_beyond_note:
        from core.note_agent_scope import SCOPED_WRITE_ACTIONS
        action = str(payload.get("action") or "").replace("-", "_").strip().lower()
        if action in SCOPED_WRITE_ACTIONS and scope.might_target(ref):
            from core.note_agent_scope import (
                SCOPE_SHARED_APPROVAL_REASON,
                SCOPE_TAINTED_APPROVAL_REASON,
            )
            if scope.shared:
                return ToolGateDecision(False, SCOPE_SHARED_APPROVAL_REASON)
            return ToolGateDecision(False, SCOPE_TAINTED_APPROVAL_REASON)
    return ToolGateDecision(True)


@dataclass
class ToolRunSecurityContext:
    """Server-owned integrity state for one agent run."""

    external_untrusted_context_seen: bool = False
    external_sources: list[str] = field(default_factory=list)
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    # Request-scoped local tools explicitly authorized by a trusted execution
    # surface (for example, TUI --yolo plus its authenticated host bridge).
    # This never authorizes personal, network, or deployment-local tools.
    unattended_tools: frozenset[str] = field(default_factory=frozenset)
    # Task-scope approval sets this for the resumed in-memory run. Chat-scope
    # approval is projected from the server-owned session history marker below.
    # The bypass affects only this automatic gate; current tool policy, ownership,
    # workspace confinement, and execution/sandbox restrictions still apply.
    approval_gate_bypassed: bool = False
    # Driven by a bearer API token, not a person at a browser. Privileged
    # tools are refused outright and no approval can lift that.
    delegated_credential: bool = False
    # Unattended, scheduled, or background invocation (never turns off the guard).
    unattended: bool = False
    explicit_untrusted_seen: bool = False
    prompt_external_untrusted_seen: bool = False
    # Untrusted content other than the note a chat was started from and the
    # server-owned descriptors every run carries: what makes a change to a
    # private note ask (`_note_edit_scope_decision`). Left unset, a run that
    # starts tainted counts, since nothing says the taint was only those.
    untrusted_beyond_note: bool | None = None

    # Origin of the taint. Only observations of the bound workspace made by
    # this server (live, or signed when replayed) keep this False; anything
    # else, including any unverifiable carrier, sets it. Arming is unchanged.
    # None means "unknown": an inherited taint then counts as external. Only a
    # server handoff that tracked the origin (a teacher takeover) passes False.
    external_origin_seen: bool | None = None
    # The user's data is in this run.
    own_data_read: bool = False
    # It was read after outside text was seen, so that text may have asked for
    # it: contacting an address of the model's choice asks first.
    private_read_after_outside: bool = False
    # A file, document or mail that the user opened or attached is in this run.
    # Tools do not ask because of it, but it can still hold text from outside.
    opened_file_seen: bool = False
    # A stored turn of Ajax used a tool that can return outside text, or one without a name.
    replayed_outside_text: bool = False
    # Explicitly inherited replayed_outside_text from a parent run or approval card.
    # None fails closed to True when _REPLAYED_TURN_SOURCE is in inherited_sources.
    inherited_replayed_outside_text: Optional[bool] = None
    # Owner and workspace a replayed observation's signature must match.
    provenance_owner: str = ""
    provenance_workspace: str = ""
    # What an earlier run had seen whose taint this run inherits: the run that asked
    # for an approval, or the model that this one replaces. Where it belongs between
    # the messages of this run is not known, so it never says that data was read later.
    inherited_sources: tuple[str, ...] = ()
    # The exact links this run's own web searches returned.
    searched_links: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if self.external_untrusted_context_seen and not self.all_sources:
            # Unknown counts as outside text, also when known sources join it.
            self.inherited_sources = ("prior tool results",)
        if self.inherited_replayed_outside_text is True:
            self.replayed_outside_text = True
        elif self.inherited_replayed_outside_text is None and any(
            str(s).strip().casefold() == _REPLAYED_TURN_SOURCE for s in self.inherited_sources
        ):
            self.replayed_outside_text = True
        if self.untrusted_beyond_note is None:
            self.untrusted_beyond_note = bool(self.external_untrusted_context_seen)
        if self.external_origin_seen is None or not self.external_untrusted_context_seen:
            self.external_origin_seen = bool(self.external_untrusted_context_seen)
        if self.external_untrusted_context_seen and (
            not self.external_sources
            or any(
                not _is_declared_local_mcp_tool(s)
                and s not in _SERVER_OWNED_CONTROL_PLANE_SOURCES
                for s in self.external_sources
            )
        ):
            self.prompt_external_untrusted_seen = True
        if any(str(s).strip().lower() in _UNNAMED_RESULT_SOURCES for s in self.inherited_sources):
            self.own_data_read = True
            self.private_read_after_outside = True
        self.private_read_after_outside |= self.own_data_read and self._outside_text_seen

    def observe_messages(self, messages: Iterable[dict]) -> None:
        """Promote untrusted prompt context without deriving authority from messages."""
        message_list = list(messages or ())
        if self.delegated_credential:
            self.approval_gate_bypassed = False
        for message in message_list:
            if not isinstance(message, dict):
                continue
            metadata = message.get("metadata")
            if not isinstance(metadata, dict):
                continue
            self.opened_file_seen |= bool(metadata.get("attachments"))
            if metadata.get("trusted") is not False:
                continue
            self.opened_file_seen |= not _OPENED_FILE_SOURCES.isdisjoint(gate_sources(metadata))
            if metadata.get("tool_gate_untrusted") is not True:
                if messages_contain_external_untrusted_context([message]):
                    self.external_untrusted_context_seen = True
                    self.prompt_external_untrusted_seen = True
                    self.external_origin_seen = True
                    # A wrapper from before the marker counts as outside text whatever its name says.
                    if "replayed context" not in self.external_sources:
                        self.external_sources.append("replayed context")
                continue
            for source in gate_sources(metadata) or ["replayed context"]:
                self._note_private_read(source.removeprefix("tool result: "))
                source = source.casefold()
                if source == _REPLAYED_TURN_SOURCE:
                    from src.tool_history import _compact_trace_gate_sources

                    used = _compact_trace_gate_sources(message)
                    self.replayed_outside_text |= not used or any(map(_asks_before_commands, used))
                if source not in self.external_sources:
                    self.external_sources.append(source)
                # Set with each source: a record can name a page and then a private read.
                self.external_untrusted_context_seen = True
                if source in _UNNAMED_RESULT_SOURCES:
                    self.own_data_read = self.private_read_after_outside = True
            self.external_untrusted_context_seen = True
            self.prompt_external_untrusted_seen = True
            if not self._verified_workspace_carrier(message, metadata):
                self.external_origin_seen = True
        if messages_contain_untrusted_beyond_note(message_list):
            self.untrusted_beyond_note = True

    @property
    def all_sources(self) -> tuple[str, ...]:
        """The names of what this run has seen and of what it inherited."""
        return tuple(dict.fromkeys((*self.external_sources, *self.inherited_sources)))

    @property
    def _outside_text_seen(self) -> bool:
        return self.external_untrusted_context_seen and (
            not self.all_sources or any(map(_written_outside, self.all_sources)))

    @property
    def outside_text_seen_for_commands(self) -> bool:
        """Whether observed/inherited context contains outside text that arms guard-off prompts."""
        sources = tuple(
            source for source in (*self.inherited_sources, *self.external_sources)
            if str(source).strip().casefold() != _REPLAYED_TURN_SOURCE
        )
        return self.external_untrusted_context_seen and (
            self.replayed_outside_text or not self.all_sources or any(map(_asks_before_commands, sources))
        )

    def _asks_with_guard_off(self, tool_name: Any, content: Any) -> bool:
        """Commands and file changes ask after outside text, whatever the guard setting says."""
        return self.outside_text_seen_for_commands and _runs_code_or_writes_files(tool_name, content)

    @property
    def images_as_links(self) -> bool:
        """Whether the answer shows images from other sites as links.

        Outside text can ask the model to put what it knows in the address of an
        image. Showing that image would send the address without a click.
        """
        return self.opened_file_seen or self._outside_text_seen or self.private_read_after_outside

    @property
    def _private_data_beside_outside_text(self) -> bool:
        """Whether both are in this run, in any order. One result can be both, such as a list of events."""
        return self.private_read_after_outside or self._outside_text_seen and (
            self.own_data_read
            or any(_returns_private_data(source.removeprefix("tool result: ")) for source in self.inherited_sources))

    def _note_private_read(self, tool_name: Any) -> None:
        if _returns_private_data(tool_name):
            self.own_data_read = True
            self.private_read_after_outside |= self._outside_text_seen

    def _verified_workspace_carrier(self, message: dict, metadata: dict) -> bool:
        from src.observation_provenance import verify_carrier

        return verify_carrier(metadata.get("gate_provenance"), message.get("content"),
                              owner=self.provenance_owner, workspace=self.provenance_workspace)

    def _autonomy_lift(self, tool_name: Any, content: Any, *, allow_autonomy: bool):
        """A live Auto/YOLO grant of the request bound to this dispatch, if any."""
        from src.agent_runtime.authority import active_request_authority
        from src.agent_runtime.execution_policy import active_binding, gate_lift

        authority = active_request_authority()
        if authority is None or self.delegated_credential or not allow_autonomy:
            return None
        grant = active_binding(authority)
        if grant is None:
            return None
        if self.provenance_workspace and grant.workspace != self.provenance_workspace:
            return None
        lift = gate_lift(grant, tool_name, content, external_origin=self.external_origin_seen)
        return lift if lift.allowed else None

    def _can_disable_external_context_gate(self, tool_name: Any) -> bool:
        """True in a trusted owner's live chat. Ajax's live chats need no sign-in, and
        other accounts may use the setting for changes to their own records."""
        if self.delegated_credential or self.unattended or self.unattended_tools:
            return False
        from src.agent_runtime.authority import active_request_authority
        from src.tool_security import owner_is_admin_or_single_user

        authority = active_request_authority()
        if authority is None or authority.inherited or not (authority.live_owner_chat or authority.personal_chat):
            return False
        if owner_is_admin_or_single_user(authority.owner):
            return True
        from src.agent_runtime.authority import PERSONAL_TOOLS, canonical_tool

        return authority.personal_chat and canonical_tool(str(tool_name)) in PERSONAL_TOOLS

    def _task_may_write_note(self, tool_name: Any) -> bool:
        """A scheduled task that asks for a note may write it after it read its owner's
        calendar or notes. Nothing else may have been read, and notes that other people
        can see count as something else."""
        from src.agent_runtime.authority import active_request_authority

        authority = active_request_authority()
        return (
            tool_name == "manage_notes"
            and authority is not None and authority.task_writes_notes
            and not self.delegated_credential
            and not self.prompt_external_untrusted_seen and not self.explicit_untrusted_seen
            and bool(self.all_sources) and set(self.all_sources) <= {"manage_calendar", "manage_notes"}
        )

    def _task_opens_search_result(self, tool_name: Any, content: Any) -> bool:
        """A scheduled task may open a link that its own web search returned.

        The model did not write such an address, so it cannot carry data out. Nothing
        but search results, web pages and the weather may have been read, and no private data.
        """
        from src.agent_runtime.authority import active_request_authority

        authority = active_request_authority()
        if (tool_name != "web_fetch" or authority is None or not authority.scheduled_task
                or self.delegated_credential or self.prompt_external_untrusted_seen or self.own_data_read
                or not self.all_sources or not set(self.all_sources) <= {"web_search", "web_fetch", "get_weather"}):
            return False
        links = _web_fetch_links(content)
        return bool(links) and set(links) <= self.searched_links

    def decision_for(self, tool_name: Any, content: Any = None, *, allow_autonomy: bool = True,
                     allow_session_bypass: bool = True) -> ToolGateDecision:
        # Checked before the bypasses below, because neither may lift it, and
        # kept independent of external_untrusted_context_seen so it holds on a
        # run where that gate never arms and raises no prompt to bypass.
        if self.delegated_credential and tool_needs_admin(tool_name, content):
            return ToolGateDecision(
                False,
                (
                    f"Tool '{tool_name}' is not available to API-token callers. "
                    "It requires an interactive session."
                ),
            )
        # YOLO restricts independent grants too. Neither an unarmed run nor
        # a legacy session bypass is consent to a sensitive operation.
        from src.agent_runtime.authority import active_request_authority
        from src.agent_runtime.execution_policy import PolicyMode, yolo_requires_confirmation

        authority = active_request_authority()
        binding = authority.autonomy if authority is not None else None
        if binding is not None and binding.mode is PolicyMode.YOLO:
            allow_session_bypass = False
            if yolo_requires_confirmation(binding, tool_name, content):
                return ToolGateDecision(False, "This operation needs separate approval under YOLO.")
        # Starting from a private note permits editing that note. Calendar
        # writes in Ask still need consent, independently of skills discovery.
        if binding is None and tool_name == "manage_calendar":
            from core.note_agent_scope import current_note_edit_scope
            if (current_note_edit_scope() is not None
                    and capabilities_for_action(tool_name, content).effects - {ToolEffect.READ_PRIVATE}):
                return ToolGateDecision(False, "Calendar changes from a note require approval.")
        if not TOOL_APPROVAL_GATE_ENABLED:
            return ToolGateDecision(True)
        gate_enabled = True
        if self._can_disable_external_context_gate(tool_name):
            try:
                from src.settings import get_setting
                gate_enabled = bool(get_setting("external_untrusted_context_gate", False))
            except Exception:
                gate_enabled = True
        if not gate_enabled and not self._asks_with_guard_off(tool_name, content):
            return ToolGateDecision(True)
        if allow_session_bypass and (self.approval_gate_bypassed or (
                isinstance(tool_name, str) and tool_name in self.unattended_tools)):
            return ToolGateDecision(True)
        scoped = _note_edit_scope_decision(
            tool_name, content, untrusted_beyond_note=bool(self.untrusted_beyond_note)
        )
        if scoped is not None:
            return scoped
        if not self.external_untrusted_context_seen:
            return ToolGateDecision(True)
        # The browser can hold the user's logins, so no Auto or YOLO grant and no
        # exception for the app's own context below lets it act here.
        if tool_name == "private_browser" and not browser_only_looks(content):
            return ToolGateDecision(
                False,
                "external untrusted context blocks browser actions other than looking at the open page"
                + (_GUARD_HELP if gate_enabled else ""),
                guard_enabled=gate_enabled,
            )
        lift = self._autonomy_lift(tool_name, content, allow_autonomy=allow_autonomy)
        if lift is not None:
            return ToolGateDecision(True, isolate_network=lift.isolate_network)

        # Scoped continuation exception for explicitly declared local MCP tools:
        # A declared write or read tool on the same MCP server is allowed if
        # the run's only untrusted context was introduced by declared local
        # tools on that server, without any explicit/error taint or external
        # message context.
        if (
            not self.prompt_external_untrusted_seen
            and not self.explicit_untrusted_seen
            and _is_authorized_local_mcp_continuation(
                tool_name, self.external_sources, content=content
            )
        ):
            return ToolGateDecision(True)

        # Skills and other server-owned descriptors are control-plane metadata
        # rather than external result content; web/document/tool-result taint
        # still gates actions that can mutate state or execute code.
        control_plane_only = bool(self.all_sources) and set(self.all_sources).issubset(
            _CONTROL_PLANE_CONTEXT_SOURCES
        )
        capabilities = capabilities_for_action(tool_name, content)
        read_only_effects = frozenset(
            {
                ToolEffect.READ_PUBLIC,
                ToolEffect.READ_WORKSPACE,
                ToolEffect.READ_PRIVATE,
                ToolEffect.BROKERED_NETWORK_READ,
                ToolEffect.USER_INTERACTION,
            }
        )
        if control_plane_only and capabilities.known and not (capabilities.effects - read_only_effects):
            return ToolGateDecision(True)
        if not capabilities.known:
            return ToolGateDecision(
                False,
                "external untrusted context blocks unknown/high-impact tool"
                + (_GUARD_HELP if gate_enabled else ""),
                guard_enabled=gate_enabled,
            )
        if (self.private_read_after_outside and tool_name in _CHOSEN_ADDRESS_TOOLS) or (
                self._private_data_beside_outside_text and _is_open_world_mcp_read_tool(tool_name)):
            return ToolGateDecision(
                False,
                "opening an address after reading private data needs approval"
                + (_GUARD_HELP if gate_enabled else ""),
                guard_enabled=gate_enabled,
            )
        blocked_effects = capabilities.effects & POST_EXTERNAL_BLOCKED_EFFECTS
        if blocked_effects == {ToolEffect.READ_PRIVATE} and _reads_own_data(tool_name):
            return ToolGateDecision(True)
        if blocked_effects == {ToolEffect.WRITE_PRIVATE} and self._task_may_write_note(tool_name):
            return ToolGateDecision(True)
        if blocked_effects == {ToolEffect.NETWORK_EGRESS} and self._task_opens_search_result(tool_name, content):
            return ToolGateDecision(True)
        if blocked_effects:
            effects = ", ".join(sorted(effect.value for effect in blocked_effects))
            return ToolGateDecision(
                False,
                f"external untrusted context blocks {effects}" + (_GUARD_HELP if gate_enabled else ""),
                guard_enabled=gate_enabled,
            )
        return ToolGateDecision(True)

    def observe_tool_result(
        self,
        tool_name: Any,
        result: Any,
        content: Any = None,
    ) -> None:
        if tool_name == "web_search" and isinstance(result, dict):
            self.searched_links.update(
                source["url"] for source in result.get("web_sources") or ()
                if isinstance(source, dict) and isinstance(source.get("url"), str) and source["url"])
        if not tool_result_should_arm_gate(tool_name, result, content):
            return
        self._note_private_read(tool_name)
        self.external_untrusted_context_seen = True
        from src.observation_provenance import is_workspace_observation
        if not (self.provenance_workspace and is_workspace_observation(tool_name, content, result)):
            self.external_origin_seen = True
        if isinstance(result, dict) and (
            result.get("untrusted_content") is True
            or not tool_result_is_successful(result)
        ):
            self.explicit_untrusted_seen = True
        if note_scope_own_result_marker(tool_name, result) is None:
            # A result about the chat's own note is that note; anything else
            # is content from outside it.
            self.untrusted_beyond_note = True
        source = result_source(tool_name, result)
        if isinstance(source, str) and source not in self.external_sources:
            self.external_sources.append(source)


def blocked_tool_result(tool_name: Any, reason: str, *, guard_enabled: bool = True) -> tuple[str, dict]:
    return (
        f"{tool_name}: BLOCKED",
        {
            "error": reason,
            "exit_code": 1,
            "blocked": True,
            "policy": "external_untrusted_context",
            "guard_enabled": bool(guard_enabled),
        },
    )
