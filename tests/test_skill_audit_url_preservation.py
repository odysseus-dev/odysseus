"""Regression tests for issue #7454 — Skill Audit URL preservation.

`improve_markdown` rewrites SKILL.md via an LLM during Skill Audit. Small or
local models can collapse full URLs in `## Procedure` (including path, query
parameters, and placeholders) down to just the bare origin. The prompt now
instructs the model to preserve URLs verbatim, and a deterministic
post-processor restores uniquely identified full URLs when a rewrite collapses
them back to their bare origin.
"""

import unittest

from services.skills import evaluation


_FULL_URL = (
    "https://gen.pollinations.ai/image/ENCODED_PROMPT"
    "?model=flux&nologo=true&key=abc123"
)


class ImproveMarkdownUrlPreservationTests(unittest.IsolatedAsyncioTestCase):
    async def test_prompt_instructs_url_preservation(self):
        captured = {}

        async def fake_llm(url, model, messages, **kwargs):
            captured["messages"] = messages
            return f"---\nname: pollinations\n---\n\n## Procedure\n\n1. Call {_FULL_URL}\n"

        md = f"---\nname: pollinations\n---\n\n## Procedure\n\n1. Call {_FULL_URL}\n"
        result = await evaluation.improve_markdown(
            md,
            {"summary": "minor edit", "issues": ["metadata: narrow tags"]},
            "transcript",
            "offline",
            "worker",
            {},
            owner="alice",
            _llm_call=fake_llm,
            _effort_for_call=lambda u, m, o: "low",
        )
        sys_prompt = captured["messages"][0]["content"]
        self.assertIn("Preserve every URL verbatim", sys_prompt)
        self.assertIn(_FULL_URL, result)

    async def test_restores_bare_url_truncated_to_origin_in_procedure(self):
        async def fake_llm(*args, **kwargs):
            return (
                "---\nname: pollinations\ndescription: Image gen\n---\n\n"
                "## Procedure\n\n1. Open https://gen.pollinations.ai\n"
            )

        md = (
            "---\nname: pollinations\ndescription: Image gen\n---\n\n"
            f"## Procedure\n\n1. Open {_FULL_URL}\n"
        )
        result = await evaluation.improve_markdown(
            md, {}, "transcript", "offline", "worker", {},
            owner="alice", _llm_call=fake_llm, _effort_for_call=lambda u, m, o: "low",
        )
        self.assertIn(f"1. Open {_FULL_URL}", result)

    async def test_restores_markdown_link_and_trailing_slash_origin(self):
        async def fake_llm(*args, **kwargs):
            return (
                "---\nname: pollinations\n---\n\n"
                "## Procedure\n\n"
                "1. [Click here](https://gen.pollinations.ai)\n"
                "2. Fallback: https://gen.pollinations.ai/.\n"
            )

        md = (
            "---\nname: pollinations\n---\n\n"
            f"## Procedure\n\n1. [Click here]({_FULL_URL})\n"
        )
        result = await evaluation.improve_markdown(
            md, {}, "transcript", "offline", "worker", {},
            owner="alice", _llm_call=fake_llm, _effort_for_call=lambda u, m, o: "low",
        )
        self.assertIn(f"[Click here]({_FULL_URL})", result)
        self.assertIn(f"Fallback: {_FULL_URL}.", result)

    async def test_preserves_placeholders_and_strips_trailing_sentence_punct(self):
        templated = (
            "https://gen.pollinations.ai/image/{ENCODED_PROMPT}"
            "?model=flux&nologo=true&key={API_KEY}"
        )
        original = (
            "---\nname: pollinations\n---\n\n"
            f"## Procedure\n\n1. Fetch {templated}.\n"
        )
        rewritten = (
            "---\nname: pollinations\n---\n\n"
            "## Procedure\n\n1. Fetch https://gen.pollinations.ai.\n"
        )
        result = evaluation._restore_truncated_urls(original, rewritten)
        self.assertEqual(
            result,
            "---\nname: pollinations\n---\n\n"
            f"## Procedure\n\n1. Fetch {templated}.\n",
        )

    def test_does_not_overwrite_intentionally_modified_url(self):
        original = f"---\nname: demo\n---\n\n## Procedure\n\n1. {_FULL_URL}\n"
        modified = _FULL_URL.replace("model=flux", "model=schnell")
        rewritten = f"---\nname: demo\n---\n\n## Procedure\n\n1. {modified}\n"
        self.assertEqual(evaluation._restore_truncated_urls(original, rewritten), rewritten)

    def test_does_not_rewrite_different_host_or_port(self):
        original = f"---\nname: demo\n---\n\n## Procedure\n\n1. {_FULL_URL}\n"
        rewritten = (
            "---\nname: demo\n---\n\n## Procedure\n\n"
            "1. https://gen.pollinations.ai.example.com\n"
            "2. https://gen.pollinations.ai:8443/other\n"
        )
        self.assertEqual(evaluation._restore_truncated_urls(original, rewritten), rewritten)

    def test_skips_ambiguous_origin_with_multiple_full_urls(self):
        original = (
            "---\nname: demo\n---\n\n## Procedure\n\n"
            "1. https://gen.pollinations.ai/image/a?model=flux\n"
            "2. https://gen.pollinations.ai/image/b?model=turbo\n"
        )
        rewritten = "---\nname: demo\n---\n\n## Procedure\n\n1. https://gen.pollinations.ai\n"
        self.assertEqual(evaluation._restore_truncated_urls(original, rewritten), rewritten)

    def test_does_not_reintroduce_deleted_url(self):
        original = f"---\nname: demo\n---\n\n## Procedure\n\n1. {_FULL_URL}\n"
        rewritten = "---\nname: demo\n---\n\n## Procedure\n\n1. Use the local image tool.\n"
        self.assertEqual(evaluation._restore_truncated_urls(original, rewritten), rewritten)


if __name__ == "__main__":
    unittest.main()
