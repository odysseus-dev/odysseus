"""An invalid use count must not hide other skills from the CLI or the API."""
import json

import pytest

from services.memory.skill_format import Skill
from services.memory.skills import SkillsManager
from tests.helpers.cli_loader import load_script


def test_list_with_malformed_current_and_legacy_counts(tmp_path, monkeypatch, capsys):
    manager = SkillsManager(str(tmp_path))
    manager._write_skill(Skill(name="current"))
    manager._write_skill(Skill(name="frequent"))
    usage = {"current": {"uses": "unknown"}, "frequent": {"uses": "12"}}
    legacy = [{"title": "older", "uses": 3}, {"title": "broken", "uses": []}]
    usage_path = tmp_path / "skills" / "_usage.json"
    legacy_path = tmp_path / "skills.json"
    usage_path.write_text(json.dumps(usage), encoding="utf-8")
    legacy_path.write_text(json.dumps(legacy), encoding="utf-8")

    cli = load_script("odysseus-skills")
    monkeypatch.setattr(cli, "_mgr", manager)
    args = cli._build_parser().parse_args(["list"])
    args.func(args)

    rows = json.loads(capsys.readouterr().out)
    assert [(row["name"], row["uses"]) for row in rows] == [
        ("frequent", 12), ("older", 3), ("broken", 0), ("current", 0),
    ]
    assert json.loads(usage_path.read_text(encoding="utf-8")) == usage
    assert json.loads(legacy_path.read_text(encoding="utf-8")) == legacy


@pytest.mark.parametrize("bad_count", [None, "unknown", [], {}, True, -1, 1.5])
def test_record_use_recovers_only_the_affected_counter(tmp_path, bad_count):
    manager = SkillsManager(str(tmp_path))
    manager._write_skill(Skill(name="shared", category="one", owner="first"))
    manager._write_skill(Skill(name="shared", category="two", owner="second"))
    other = {"uses": 5, "last_used": 123}
    manager._save_usage({
        "first::shared": {"uses": bad_count, "audit_verdict": "pass"},
        "second::shared": other,
    })

    assert manager.load(owner="second")[0]["uses"] == 5
    assert manager.load(owner="first")[0]["uses"] == 0
    manager.record_use("shared", owner="first")
    usage = manager._load_usage()
    assert usage["first::shared"]["uses"] == 1
    assert usage["first::shared"]["audit_verdict"] == "pass"
    assert usage["second::shared"] == other


def test_record_use_keeps_valid_counts_and_recovers_a_malformed_row(tmp_path):
    manager = SkillsManager(str(tmp_path))
    manager._save_usage({"valid": {"uses": "7"}, "broken": None})

    manager.record_use("valid")
    manager.record_use("broken")
    usage = manager._load_usage()
    assert usage["valid"]["uses"] == 8
    assert usage["broken"]["uses"] == 1
