"""Regression: the agent tool-RAG domain classifier had no contacts domain,
so contact-lookup requests matched no domain, were flagged low_signal, and had
tool retrieval SKIPPED entirely — the model only received ALWAYS_AVAILABLE tools
(manage_memory, ask_user, update_plan) and never `resolve_contact`/`manage_contact`,
so it could not look up contacts from the CardDAV address book (it looped on
manage_memory instead).

Root cause: `_classify_agent_request` in src/agent_loop.py sets
`low_signal = not continuation and not domains`; with no `contacts` domain,
prompts like "What is Massimo's contact?" matched nothing → low_signal →
retrieval skipped.

The classifier is deterministic string matching (no embeddings / no DB), so it
can be exercised directly.
"""

from backend.agent.prompt_tools import _DOMAIN_RULES, _DOMAIN_TOOL_MAP, _domain_rules_for_tools








def test_contacts_domain_seeds_resolve_and_manage_contact():
    """The domain must seed the actual contacts tools so they are offered even
    when semantic retrieval misses."""
    assert _DOMAIN_TOOL_MAP["contacts"] == {"resolve_contact", "manage_contact"}


def test_contacts_domain_has_a_rule_pack():
    """Every domain in _DOMAIN_TOOL_MAP needs a matching _DOMAIN_RULES entry,
    otherwise _domain_rules_for_tools raises KeyError when the tools are selected."""
    assert "contacts" in _DOMAIN_RULES
    rules = _domain_rules_for_tools({"resolve_contact"})
    assert any("Contacts rules" in r for r in rules)


