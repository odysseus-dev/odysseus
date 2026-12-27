from types import SimpleNamespace
import logging

from backend.agent.prompt_assembly import (
    PromptAssemblyDependencies,
    PromptCache,
    build_system_prompt,
)


def _dependencies(**overrides):
    values = {
        "_QWEN38_TOOL_ROUTER_PROMPT": "router prompt",
        "_QWEN38_WORKSPACE_TOOL_ROUTER_PROMPT": "workspace router prompt",
        "_WORKSPACE_AGENT_TOOLS": set(),
        "_backend_runtime_context_message": lambda: None,
        "_build_base_prompt": lambda *args, **kwargs: ("base prompt", "fresh skill index"),
        "_client_runtime_context_message": lambda *_: None,
        "_compact_email_draft_context": lambda content: content,
        "_extract_last_user_message": lambda messages: next(
            (m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), ""
        ),
        "_filter_raw_browser_mcp_schemas": lambda schemas, _disabled: schemas,
        "_has_recent_email_tool_context": lambda _messages: False,
        "_is_native_artifact_workspace_turn": lambda *_: False,
        "_is_qwen38_tool_router": lambda _model: False,
        "_local_computer_rules": lambda: "local computer rules",
        "_minimal_recent_notes_tool_context_message": lambda _messages: None,
        "_native_artifact_workspace_rules": lambda _workspace: "native artifact rules",
        "_native_local_media_inputs": lambda *_: False,
        "_native_media_workspace_rules": lambda _workspace: "native media rules",
        "_safe_runtime_value": lambda value, **_kwargs: str(value),
        "_tui_host_bridge_is_usable": lambda _context: False,
        "_tui_local_tool_constrained_turn": lambda *_args, **_kwargs: False,
        "_with_raw_browser_mcp_hidden": lambda _mgr, disabled, _tools: disabled,
        "_workspace_agents_context_message": lambda _workspace: None,
        "_workspace_coding_rules": lambda _workspace, **_kwargs: "workspace rules",
        "get_builtin_overrides": lambda: {},
        "get_setting": lambda _name, default=None: default,
        "load_user_preferences": lambda _owner: {},
        "logger": logging.getLogger("prompt-assembly-test"),
        "session_for_skills": lambda: SimpleNamespace(),
        "set_active_document": lambda _document_id: None,
        "set_active_model": lambda _model: None,
        "untrusted_context_message": lambda label, content: {
            "role": "user",
            "content": f"<{label}>\n{content}",
            "metadata": {"trusted": False},
        },
    }
    values.update(overrides)
    return PromptAssemblyDependencies(**values)


def test_base_cache_reuses_same_key_and_refreshes_untrusted_skill_index(monkeypatch):
    import sys
    import types
    import services.memory.skills as skills_module

    calls = []

    def build_base(*args, **kwargs):
        revision = len(calls) + 1
        calls.append(kwargs.get("owner"))
        return (f"base revision {revision}", f"skill index revision {revision}")

    class SkillsStub:
        def __init__(self, _data_dir):
            pass

        def load(self, owner=None):
            return []

        def get_relevant_skills(self, *_args, **_kwargs):
            return []

    monkeypatch.setattr(skills_module, "SkillsManager", SkillsStub)
    monkeypatch.setitem(
        sys.modules,
        "routes.prefs_routes",
        types.SimpleNamespace(_load_for_user=lambda _owner=None: {
            "skills_enabled": True,
            "auto_approve_skills": True,
        }),
    )
    deps = _dependencies(
        _build_base_prompt=build_base,
        _backend_runtime_context_message=lambda: None,
        _client_runtime_context_message=lambda _context: None,
        _workspace_agents_context_message=lambda _workspace: None,
    )
    cache = PromptCache()
    request = [{"role": "user", "content": "hello"}]

    first, _ = build_system_prompt(
        deps, cache, request, "test-model", None, None, owner="alice",
    )
    assert next(m for m in first if m.get("_agent_injected") == "prompt")["content"] == "base revision 1"
    first_skills = next(m for m in first if m.get("metadata", {}).get("trusted") is False)
    assert "skill index revision 1" in first_skills["content"]

    second, _ = build_system_prompt(
        deps, cache, request, "test-model", None, None, owner="alice",
    )
    assert len(calls) == 2, "same-key cache hit must rebuild the user-editable skill index"
    assert next(m for m in second if m.get("_agent_injected") == "prompt")["content"] == "base revision 1"
    second_skills = next(m for m in second if m.get("metadata", {}).get("trusted") is False)
    assert "skill index revision 2" in second_skills["content"]
    assert "skill index revision 2" not in cache.base_prompt

    third, _ = build_system_prompt(
        deps, cache, request, "test-model", None, None, owner="bob",
    )
    assert len(calls) == 3, "owner changes must miss the base prompt cache"
    assert next(m for m in third if m.get("_agent_injected") == "prompt")["content"] == "base revision 3"
    third_skills = next(m for m in third if m.get("metadata", {}).get("trusted") is False)
    assert "skill index revision 3" in third_skills["content"]


def test_qwen_router_keeps_provider_specific_prompt_and_conversation():
    deps = _dependencies(
        _is_qwen38_tool_router=lambda model: model == "qwen38",
        _tui_local_tool_constrained_turn=lambda *_args, **_kwargs: True,
    )
    messages = [{"role": "user", "content": "run this"}]
    result, schemas = build_system_prompt(
        deps, PromptCache("cached", ()), messages, "qwen38", None, None
    )
    assert result == [
        {"role": "system", "content": "workspace router prompt", "_agent_injected": "prompt"},
        {"role": "user", "content": "run this"},
    ]
    assert schemas == []

    preserved_messages = [
        {"role": "user", "content": "antecedent"},
        {
            "role": "system",
            "content": "generated merged prompt",
            "_agent_injected": "merged_prompt",
            "_agent_base_message": {"role": "system", "content": "caller-owned base"},
        },
        {"role": "assistant", "content": "tool call result pair"},
        {"role": "user", "content": "current request"},
    ]
    preserved, _ = build_system_prompt(
        deps,
        PromptCache(),
        preserved_messages,
        "qwen38",
        None,
        None,
        preserve_conversation=True,
    )
    assert preserved == [
        {"role": "system", "content": "workspace router prompt", "_agent_injected": "prompt"},
        {"role": "user", "content": "antecedent"},
        {"role": "system", "content": "caller-owned base"},
        {"role": "assistant", "content": "tool call result pair"},
        {"role": "user", "content": "current request"},
    ]


def test_request_runtime_context_stays_out_of_shared_base_cache(monkeypatch):
    import src.integrations

    monkeypatch.setattr(src.integrations, "get_integrations_prompt", lambda: None)
    deps = _dependencies(
        _backend_runtime_context_message=lambda: {
            "role": "user",
            "content": "backend runtime detail",
        },
        _client_runtime_context_message=lambda _context: {
            "role": "user",
            "content": "client runtime detail",
        },
    )
    cache = PromptCache()
    result, _ = build_system_prompt(
        deps,
        cache,
        [{"role": "user", "content": "hello"}],
        "test-model",
        None,
        None,
        suppress_skills=True,
        client_runtime_context={"surface": "test"},
    )
    contents = [message.get("content") for message in result]
    assert "backend runtime detail" in contents
    assert "client runtime detail" in contents
    assert contents.index("base prompt") < contents.index("backend runtime detail")
    assert contents.index("base prompt") < contents.index("client runtime detail")
    assert "backend runtime detail" not in cache.base_prompt
    assert "client runtime detail" not in cache.base_prompt


def test_active_document_is_untrusted_and_inserted_near_last_user(monkeypatch):
    import src.integrations

    monkeypatch.setattr(src.integrations, "get_integrations_prompt", lambda: None)
    document = SimpleNamespace(
        id="doc-1",
        title="Draft",
        language="email",
        current_content="To: person@example.com\nSubject: Hello\n---\nDraft body",
    )
    deps = _dependencies()
    messages = [
        {"role": "system", "content": "caller system"},
        {"role": "user", "content": "please revise it"},
    ]
    result, _ = build_system_prompt(
        deps,
        PromptCache(),
        messages,
        "test-model",
        document,
        None,
        suppress_skills=True,
    )
    document_contexts = [
        message for message in result
        if message.get("metadata", {}).get("trusted") is False
        and "ACTIVE EMAIL DRAFT" in message.get("content", "")
    ]
    assert len(document_contexts) == 1
    assert document_contexts[0]["role"] == "user"
    assert result.index(document_contexts[0]) > next(
        index for index, message in enumerate(result)
        if message.get("_agent_injected") == "merged_prompt"
    )
    assert result.index(document_contexts[0]) < next(
        index for index, message in enumerate(result)
        if message.get("role") == "user" and message.get("content") == "please revise it"
    )
