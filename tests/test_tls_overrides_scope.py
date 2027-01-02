"""Scope tests for src/tls_overrides.

#722 / PR #769 added an opt-in extra CA bundle (LLM_CA_BUNDLE) for
private-CA LLM providers. The whole point is that the override stays
SCOPED — it must extend trust for the intended outbound LLM provider
requests only, and never:

  - touch arbitrary URL fetching (web_fetch, document downloads, generic
    httpx.get from any other module),
  - touch browser-facing TLS (anything our app serves over HTTPS),
  - weaken httpx's process-wide defaults,
  - silently disable certificate verification.

These tests prove that. They enumerate the call sites of `llm_verify()`
in the source tree and assert they match an allowlist; they verify the
override module itself never reaches for the well-known "skip TLS
verification" knobs; and they pin the safe default (verify=True) when
LLM_CA_BUNDLE is unset.

If a future change threads `llm_verify()` into a non-LLM HTTP path, the
first test fails and the contributor either has to justify the new
caller (and add it to ALLOWED_CALLERS with a comment) or revert. That
keeps the security-sensitive helper hard to misuse.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


# Files that legitimately need llm_verify() applied to their outbound
# httpx calls because the URL is an LLM provider's API. Every caller here
# is a discrete LLM HTTP entry point and intentional. Any addition must
# come with its own justification in code review.
ALLOWED_CALLERS = frozenset({
    "src/llm_core.py",          # shared AsyncClient used by stream_llm
    "routes/model_routes.py",   # _probe_endpoint + _ping_endpoint
    "src/url_safety.py",        # configured image model APIs only, never image downloads
    "src/clean_agent_preview.py",                # Ajax completions + llama.cpp health check
    "src/model_context.py",                      # synchronous context window probe of the model endpoint
    "src/agent_runtime/context_resolution.py",   # context window probe of the model endpoint
    "src/editor_agent_model.py",                 # photo editor planner completions + model list
})


def _grep_files(pattern: str) -> set[str]:
    """Return the set of repo-relative .py file paths whose body matches
    `pattern`. Skips tests, the override module itself, and worktree
    scratch dirs."""
    rx = re.compile(pattern)
    hits: set[str] = set()
    for path in REPO.rglob("*.py"):
        rel = path.relative_to(REPO).as_posix()
        if rel.startswith("tests/"):
            continue
        if rel == "src/tls_overrides.py":  # definition site, not a caller
            continue
        if rel.startswith(".claude/") or "/.claude/" in rel:
            continue
        try:
            body = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if rx.search(body):
            hits.add(rel)
    return hits


def test_llm_verify_only_used_in_allowlisted_files():
    """llm_verify() must only be consumed by the LLM provider HTTP path.

    The extra CA bundle is scoped to the known model HTTP entry points.
    If a future PR threads llm_verify() into web_fetch, search providers,
    embeddings, gallery downloads, webhook delivery, or any other
    arbitrary-URL caller, that's a scope expansion and a security review.
    Adding a file to ALLOWED_CALLERS requires a written justification.
    """
    callers = _grep_files(r"\bllm_verify\s*\(")
    unexpected = callers - ALLOWED_CALLERS
    missing = ALLOWED_CALLERS - callers
    assert not unexpected, (
        f"llm_verify() called from unexpected file(s): {sorted(unexpected)}. "
        f"Expected scope: {sorted(ALLOWED_CALLERS)}. If the new caller is an "
        "LLM provider HTTP entry point, add it to ALLOWED_CALLERS with a "
        "comment; if it's not, do not thread the extra CA bundle into it."
    )
    assert not missing, (
        f"llm_verify() no longer called from {sorted(missing)} — the "
        "extra CA bundle integration regressed or the allowlist is stale."
    )


def test_image_downloads_keep_default_certificate_trust(monkeypatch):
    from src import tls_overrides, url_safety

    model_trust = object()
    monkeypatch.setattr(tls_overrides, "llm_verify", lambda: model_trust)
    transport_options = []

    def transport(**options):
        transport_options.append(options)
        return object()

    monkeypatch.setattr(url_safety, "SafeAsyncTransport", transport)
    monkeypatch.setattr("httpx.AsyncClient", lambda **options: options)
    download = url_safety.image_http_client(timeout=3)
    model = url_safety.image_http_client(timeout=3, model_endpoint=True)

    assert transport_options[0]["verify"] is True
    assert transport_options[1]["verify"] is model_trust
    for client in (download, model):
        assert client["follow_redirects"] is False
        assert client["trust_env"] is False


def test_agent_model_requests_use_the_extra_ca_bundle(monkeypatch):
    """Ajax and the photo editor planner call the configured model endpoint
    with their own clients, so each needs the bundle."""
    import asyncio

    import httpx

    from src import clean_agent_preview, editor_agent_model
    from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
    from src.tool_policy import ToolPolicy
    from src.turn_contract import resolve_turn_contract

    model_trust = object()
    for module in (clean_agent_preview, editor_agent_model):
        monkeypatch.setattr(module, "llm_verify", lambda: model_trust)
    opened = []

    def refuse(**options):
        opened.append(options)
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "AsyncClient", refuse)
    monkeypatch.setattr(httpx, "Client", refuse)
    base = "https://model.invalid/v1"
    chat_url = f"{base}/chat/completions"
    messages = [{"role": "user", "content": "hi"}]

    async def ajax_turn():
        contract = resolve_turn_contract(capabilities=set(), schemas=[], policy=ToolPolicy())
        async for _ in clean_agent_preview.stream_preview(
            endpoint_url=chat_url, model="Ajax", messages=messages, headers={},
            turn_contract=contract, session_id=None, owner="tester", disabled_tools=set(), tool_policy=None,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=chat_url, model="Ajax"),
        ):
            pass

    async def reachability_probe():
        editor_agent_model.probe_models(base)

    for request in (
        ajax_turn,
        lambda: clean_agent_preview.is_llama_server(chat_url),
        lambda: editor_agent_model._post_chat(base, "m", messages, {}, 1),
        lambda: editor_agent_model._served_models(base),
        reachability_probe,
    ):
        opened.clear()
        try:
            asyncio.run(request())
        except httpx.ConnectError:
            pass
        assert opened, "the request opened no client"
        assert all(options.get("verify") is model_trust for options in opened)


def test_tls_overrides_does_not_weaken_global_tls():
    """src/tls_overrides must never reach for a TLS-weakening knob.

    Several common ways to silently weaken TLS in Python:
      - ssl._create_default_https_context = ssl._create_unverified_context
      - ssl._create_unverified_context (used as a default)
      - urllib3.disable_warnings(...)
      - httpx.AsyncClient(verify=False) (anywhere — must stay verify=True
        or an SSLContext)
      - requests.packages.urllib3.disable_warnings(...)

    The override module must only EXTEND trust by loading an additional
    bundle into an ssl.SSLContext built on top of the system default. It
    must never silently disable verification.
    """
    body = (REPO / "src" / "tls_overrides.py").read_text(encoding="utf-8")
    forbidden = [
        r"_create_default_https_context\s*=",
        r"_create_unverified_context",
        r"disable_warnings",
        r"verify\s*=\s*False",
    ]
    for pat in forbidden:
        assert not re.search(pat, body), (
            f"src/tls_overrides.py contains forbidden pattern {pat!r}. "
            "The extra CA bundle must only ADD trust, never weaken it."
        )


def test_llm_verify_default_is_true_when_env_unset():
    """When LLM_CA_BUNDLE is unset, llm_verify() must return True so httpx
    falls through to its built-in trust store. This is the safe default —
    operators have to opt in to get any change at all."""
    os.environ.pop("LLM_CA_BUNDLE", None)
    import importlib

    import src.tls_overrides as mod
    importlib.reload(mod)
    assert mod.llm_verify() is True, (
        f"Default llm_verify() must be True (httpx built-in trust store); "
        f"got {mod.llm_verify()!r}. An accidental non-True default would "
        "turn an opt-in extension into a process-wide change."
    )


def test_llm_verify_falls_back_to_true_for_missing_bundle_file():
    """Pointing LLM_CA_BUNDLE at a non-existent path must NOT raise and
    must fall back to verify=True (system trust). A misconfigured env var
    on a deploy box should never produce a silently TLS-disabled process."""
    os.environ["LLM_CA_BUNDLE"] = "/nonexistent/path/extra-roots.pem"
    try:
        import importlib

        import src.tls_overrides as mod
        importlib.reload(mod)
        assert mod.llm_verify() is True
    finally:
        os.environ.pop("LLM_CA_BUNDLE", None)
