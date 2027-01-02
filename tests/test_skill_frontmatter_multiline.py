"""Frontmatter values may continue on indented lines, as in most published skills.

The parser read one line per key, so ``description: >`` stored ">" and text that
started on the next line was dropped. An import rewrites SKILL.md from the
parsed fields, so the description was then gone from the file too.
"""
import pytest

from services.memory.skill_format import Skill, parse_frontmatter
from services.memory.skills import SkillsManager


def _description(*lines):
    text = "\n".join(["---", "name: demo", *lines, "version: 1.10", "---", "", "Body."])
    frontmatter, body = parse_frontmatter(text)
    assert frontmatter["name"] == "demo"
    assert frontmatter["version"] == "1.10"
    assert body == "Body."
    return frontmatter["description"]


@pytest.mark.parametrize("lines, expected", [
    (["description: >", "  Reviews a pull", "  request."], "Reviews a pull request."),
    (["description: >-", "  First part.", "", "  Second part."], "First part.\nSecond part."),
    (["description: |", "  First line.", "    Indented line."], "First line.\n  Indented line."),
    (["description: |-  # note", "  Use when: asked", "  # not a comment"],
     "Use when: asked\n# not a comment"),
    (["description:", "  Reviews a pull", "  request."], "Reviews a pull request."),
    (["description: Reviews a pull", "  request."], "Reviews a pull request."),
    (['description: "Reviews: a pull', '  request."'], "Reviews: a pull request."),
    (["description: Reviews a pull", "  # a comment", "  request."], "Reviews a pull request."),
    (["description: >"], ""),
    (["description: one line"], "one line"),
    (["description: a > b"], "a > b"),
])
def test_description(lines, expected):
    assert _description(*lines) == expected


def test_block_lists_and_nested_mappings_are_not_read_as_text():
    frontmatter, _ = parse_frontmatter(
        "---\nmetadata:\n  # who\n  author: someone\ntags:\n  - git\n  - review\nstatus: draft\n---\n"
    )
    assert frontmatter == {"metadata": [], "tags": ["git", "review"], "status": "draft"}


def test_multiline_description_survives_saving():
    skill = Skill.from_markdown("---\nname: demo\ndescription: |\n  One: a\n  Two: b\n---\nBody.\n")
    for _ in range(3):
        skill = Skill.from_markdown(skill.to_markdown())
    assert skill.description == "One: a\nTwo: b"


def test_imported_skill_keeps_its_description(tmp_path):
    source = "---\nname: demo\ndescription: >\n  Reviews a pull\n  request.\n---\n\nBody.\n"
    manager = SkillsManager(str(tmp_path))

    manager.import_bundle_from_files({"skills/demo/SKILL.md": source}, owner="alice")

    assert [s["description"] for s in manager.load(owner="alice") if s["name"] == "demo"] == [
        "Reviews a pull request."
    ]
