"""Owner-boundary regression tests for the manage_research agent tool."""

import json

import pytest

import src.tools.research as research
from src.owner_identity import DEFAULT_LOCAL_OWNER


@pytest.fixture
def research_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(research, "DEEP_RESEARCH_DIR", str(tmp_path))
    return tmp_path


def _save(research_dir, rid, owner, *, query=None, include_owner=True):
    path = research_dir / f"{rid}.json"
    data = {
        "query": query or f"{owner or 'legacy'} report",
        "result": f"private result for {owner or 'legacy'}",
        "sources": [],
        "completed_at": 123,
    }
    if include_owner:
        data["owner"] = owner
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


async def test_authenticated_list_only_returns_owned_research(research_dir, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    _save(research_dir, "alice-report", "alice", query="Alice private title")
    _save(research_dir, "bob-report", "bob", query="Bob private title")
    _save(
        research_dir,
        "legacy-report",
        None,
        query="Legacy private title",
        include_owner=False,
    )

    result = await research.do_manage_research('{"action":"list"}', owner="alice")

    assert "Alice private title" in result["output"]
    assert "alice-report" in result["output"]
    assert "Bob private title" not in result["output"]
    assert "bob-report" not in result["output"]
    assert "Legacy private title" not in result["output"]
    assert "legacy-report" not in result["output"]


@pytest.mark.parametrize("action", ["read", "open", "view", "get"])
async def test_authenticated_read_aliases_hide_foreign_research(research_dir, monkeypatch, action):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    _save(research_dir, "bob-report", "bob")

    foreign = await research.do_manage_research(
        json.dumps({"action": action, "id": "bob-report"}), owner="alice"
    )

    assert foreign == {"error": "Research 'bob-report' not found."}
    assert "private result" not in str(foreign)


async def test_authenticated_delete_cannot_remove_foreign_research(research_dir, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    foreign_path = _save(research_dir, "bob-report", "bob")

    foreign = await research.do_manage_research(
        '{"action":"delete","id":"bob-report"}', owner="alice"
    )

    assert foreign == {"error": "Research 'bob-report' not found."}
    assert foreign_path.exists()


async def test_authenticated_owner_can_read_and_delete_own_research(research_dir, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    own_path = _save(research_dir, "alice-report", "alice")

    opened = await research.do_manage_research(
        '{"action":"read","id":"alice-report"}', owner="alice"
    )
    deleted = await research.do_manage_research(
        '{"action":"delete","id":"alice-report"}', owner="alice"
    )

    assert "private result for alice" in opened["output"]
    assert deleted == {"output": "Deleted research 'alice-report'.", "exit_code": 0}
    assert not own_path.exists()


async def test_missing_owner_fails_closed_when_auth_is_enabled(research_dir, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    saved_path = _save(research_dir, "alice-report", "alice")

    listed = await research.do_manage_research('{"action":"list"}')
    opened = await research.do_manage_research('{"action":"read","id":"alice-report"}')
    deleted = await research.do_manage_research('{"action":"delete","id":"alice-report"}')

    assert listed["output"] == "No research found in the library."
    assert opened == {"error": "Research 'alice-report' not found."}
    assert deleted == opened
    assert saved_path.exists()


async def test_auth_disabled_preserves_ownerless_single_user_access(research_dir, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    saved_path = _save(research_dir, "legacy-report", None, include_owner=False)

    listed = await research.do_manage_research('{"action":"list"}')
    opened = await research.do_manage_research('{"action":"read","id":"legacy-report"}')
    deleted = await research.do_manage_research('{"action":"delete","id":"legacy-report"}')

    assert "legacy-report" in listed["output"]
    assert "private result for legacy" in opened["output"]
    assert deleted == {"output": "Deleted research 'legacy-report'.", "exit_code": 0}
    assert not saved_path.exists()


async def test_auth_disabled_preserves_default_local_access(research_dir, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    saved_path = _save(research_dir, "local-report", DEFAULT_LOCAL_OWNER)

    listed = await research.do_manage_research('{"action":"list"}')
    opened = await research.do_manage_research('{"action":"read","id":"local-report"}')
    deleted = await research.do_manage_research('{"action":"delete","id":"local-report"}')

    assert "local-report" in listed["output"]
    assert f"private result for {DEFAULT_LOCAL_OWNER}" in opened["output"]
    assert deleted == {"output": "Deleted research 'local-report'.", "exit_code": 0}
    assert not saved_path.exists()


async def test_auth_disabled_still_hides_named_owners_research(research_dir, monkeypatch):
    """Single-user mode keeps its own legacy records, and nothing else.

    `_auth_disabled()` alone returns True for every record, including ones
    stamped with a real username. Any instance that ran multi-user and later had
    auth switched off would hand its whole back-catalogue to the tool while the
    Library panel, which has no auth-state fallback, showed nothing.
    """
    monkeypatch.setenv("AUTH_ENABLED", "false")
    legacy = _save(research_dir, "legacy-report", None, include_owner=False)
    alice = _save(research_dir, "alice-report", "alice")

    listed = await research.do_manage_research('{"action":"list"}')
    opened = await research.do_manage_research('{"action":"read","id":"alice-report"}')
    deleted = await research.do_manage_research('{"action":"delete","id":"alice-report"}')

    assert "legacy-report" in listed["output"]
    assert "alice-report" not in listed["output"]
    assert "private result for alice" not in json.dumps(opened)
    assert opened == {"error": "Research 'alice-report' not found."}
    assert deleted == opened
    assert alice.exists()
    assert legacy.exists()


async def test_malformed_record_is_hidden_and_not_deleted(research_dir, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    malformed_path = research_dir / "malformed.json"
    malformed_path.write_text("not json", encoding="utf-8")

    listed = await research.do_manage_research('{"action":"list"}', owner="alice")
    opened = await research.do_manage_research('{"action":"read","id":"malformed"}', owner="alice")
    deleted = await research.do_manage_research('{"action":"delete","id":"malformed"}', owner="alice")

    assert listed["output"] == "No research found in the library."
    assert opened == {"error": "Research 'malformed' not found."}
    assert deleted == opened
    assert malformed_path.exists()



async def test_symlink_escape_is_hidden_and_not_deleted(research_dir, monkeypatch):
    """An in-root symlink must not expose JSON outside research storage."""
    monkeypatch.setenv("AUTH_ENABLED", "true")

    outside_path = (
        research_dir.parent
        / f"{research_dir.name}-outside-research-secret.json"
    )
    outside_path.write_text(
        json.dumps(
            {
                "owner": "alice",
                "query": "Outside private title",
                "result": "outside private body",
                "sources": [],
                "completed_at": 999,
            }
        ),
        encoding="utf-8",
    )

    link = research_dir / "linked-report.json"

    try:
        link.symlink_to(outside_path)
    except (OSError, NotImplementedError) as exc:
        outside_path.unlink(missing_ok=True)
        pytest.skip(f"symlinks unavailable: {exc}")

    try:
        listed = await research.do_manage_research(
            '{"action":"list"}',
            owner="alice",
        )
        opened = await research.do_manage_research(
            '{"action":"read","id":"linked-report"}',
            owner="alice",
        )
        deleted = await research.do_manage_research(
            '{"action":"delete","id":"linked-report"}',
            owner="alice",
        )

        assert "linked-report" not in listed["output"]
        assert "Outside private title" not in listed["output"]
        assert "outside private body" not in listed["output"]

        expected = {
            "error": "Research 'linked-report' not found."
        }

        assert opened == expected
        assert deleted == expected

        assert outside_path.exists()
        assert link.is_symlink()
    finally:
        link.unlink(missing_ok=True)
        outside_path.unlink(missing_ok=True)
