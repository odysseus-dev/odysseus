from __future__ import annotations

from backend.agent import prompt_tools


def test_assemble_prompt_preserves_catalog_order_and_filters_disabled_tools():
    rendered = prompt_tools.assemble_prompt(
        {"second", "first", "hidden"},
        {"hidden"},
        tool_sections={
            "first": "```python\nfirst()\n```",
            "second": "- second hint",
            "hidden": "```bash\nhidden\n```",
        },
        agent_preamble="preamble",
        agent_rules="rules",
        api_agent_rules="api rules",
        domain_rules_for_tools=lambda names: ["domain: " + ",".join(sorted(names))],
        section_for=lambda name, default: default,
    )

    assert rendered == (
        "preamble\n\n```python\nfirst()\n```\n\n"
        "## Additional tools\n- second hint\n\nrules\n\ndomain: first,second"
    )


def test_prompt_tool_compact_artifact_surface_keeps_specialized_prompt():
    rendered = prompt_tools.assemble_prompt(
        {"write_file", "inspect_media"},
        compact=True,
        tool_sections={},
        agent_preamble="unused",
        agent_rules="unused",
        api_agent_rules="unused",
        domain_rules_for_tools=lambda names: ["unused"],
        section_for=lambda name, default: default,
    )

    assert rendered.startswith("You are an AI assistant creating a workspace artifact.")
    assert "native tool schemas" not in rendered
