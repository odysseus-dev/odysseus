"""Whether a turn runs on the compact (clean v3) preview runtime.

The chat route decides this once, from facts known before context
preparation, and uses that one value both to prepare the turn (its typed
context resolution) and to stamp the turn contract's selection mode. The
agent loop dispatches on that stamp. Keeping both sides here, with no other
imports, means preparation and dispatch read one rule and cannot drift.

Runtime selection is not authority: it grants or denies no operation.
"""

COMPACT_PREVIEW_MODE = "clean_compact_v3_preview"


def uses_compact_preview_runtime(
    *,
    clean_route_requested: bool,
    turn_contract_enabled: bool,
    agent_mode: bool,
    agent_permitted: bool,
    image_generation: bool,
) -> bool:
    """The single compact-runtime eligibility rule for one turn.

    ``turn_contract_enabled`` is the route's contract policy for this turn
    (exact approvals, TUI surface and full-schema routes opt out).
    ``agent_permitted`` is false when the user's privileges demote the turn
    to plain chat; image generation sessions run their own execution path.
    """
    return bool(
        clean_route_requested
        and turn_contract_enabled
        and agent_mode
        and agent_permitted
        and not image_generation
    )


def is_compact_preview_contract(turn_contract) -> bool:
    """Whether a turn contract was stamped for the compact runtime."""
    return (
        turn_contract is not None
        and getattr(turn_contract, "selection_mode", None) == COMPACT_PREVIEW_MODE
    )


NATIVE_TOOL_CALL_LIMIT = 32


NATIVE_ROUND_LIMIT = 64


INTERACTIVE_TOOL_CALL_LIMIT = 18


INTERACTIVE_BROWSER_TOOL_CALL_LIMIT = 30


UNLIMITED_TOOL_CALL_LIMIT = 1_000_000


INTERACTIVE_ROUND_LIMIT = 8


def native_execution_limits(max_rounds):
    """Return bounded limits for a validated unattended native workspace."""
    try:
        round_limit = max(1, min(int(max_rounds), NATIVE_ROUND_LIMIT))
    except (TypeError, ValueError):
        round_limit = 8
    return round_limit, NATIVE_TOOL_CALL_LIMIT


def interactive_execution_limit(max_rounds):
    """Honor the WebUI agent-step setting for the compact preview loop.

    A configured finite budget is the user's explicit instruction and is
    honored up to the same 200 ceiling the settings endpoint enforces.
    INTERACTIVE_ROUND_LIMIT remains the fallback when no budget is resolvable
    (adaptive ``None`` mode or a malformed value), so a turn still terminates.
    """
    if max_rounds is None:
        return INTERACTIVE_ROUND_LIMIT
    try:
        return max(1, min(int(max_rounds), 200))
    except (TypeError, ValueError):
        return INTERACTIVE_ROUND_LIMIT


def interactive_tool_call_limit(max_tool_calls, *, browser_offered=False):
    """Honor the configured agent tool-call budget; 0 means unlimited.

    Matches the main agent loop, which treats ``max_tool_calls <= 0`` as
    unbounded. The INTERACTIVE_* constants remain the fallback for a
    malformed value.
    """
    default = (
        INTERACTIVE_BROWSER_TOOL_CALL_LIMIT if browser_offered
        else INTERACTIVE_TOOL_CALL_LIMIT
    )
    try:
        budget = int(max_tool_calls)
    except (TypeError, ValueError):
        return default
    if budget <= 0:
        return UNLIMITED_TOOL_CALL_LIMIT
    return budget


NATIVE_WORKSPACE_READ_TOOLS = frozenset({
    'inspect_media', 'extract_text', 'transcribe_media', 'read_file', 'ls', 'get_workspace',
    'pdf_extract', 'glob', 'grep',
})


NATIVE_WORKSPACE_WRITE_TOOLS = frozenset({'write_file', 'edit_file'})


NATIVE_WORKSPACE_EXECUTE_TOOLS = frozenset({'python'})


NATIVE_WORKSPACE_TOOLS = (
    NATIVE_WORKSPACE_READ_TOOLS
    | NATIVE_WORKSPACE_WRITE_TOOLS
    | NATIVE_WORKSPACE_EXECUTE_TOOLS
)


def unattended_native_runtime(client_runtime_context):
    """Recognize a native client without a clarification channel."""
    context = client_runtime_context if isinstance(client_runtime_context, dict) else {}
    return bool(
        context.get('surface') == 'odysseus-native'
        and (context.get('unattended_mode') is True or context.get('interaction_mode') == 'cook')
    )


def native_workspace_runtime(client_runtime_context, workspace):
    """Recognize the already-sanitized unattended native workspace surface."""
    return bool(workspace and unattended_native_runtime(client_runtime_context)
                and client_runtime_context.get('terminal_agent') is True)
