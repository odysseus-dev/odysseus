"""Skill tests and audits run without a turn contract, also for a model set to Ajax Router."""
import pytest

from services.skills import agent_runner
from src import spec_router
from src.agent_runtime import model_tool_surface
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import frames, script


async def test_skill_audit_arm_reaches_a_model_in_spec_mode(monkeypatch, security_admin):  # noqa: F811
    async def forbidden(*args, **kwargs):
        pytest.fail("the router ran without an admitted contract")

    monkeypatch.setattr(spec_router, "spec_route_tools_async", forbidden)
    monkeypatch.setattr(model_tool_surface, "_configured_model_tool_surface_raw", lambda *a, **k: "spec")
    requests = script(monkeypatch, [frames(answer="A short story.")])

    transcript, _stats, approval = await agent_runner.run_audit_arm(
        [{"role": "user", "content": "Tell me a short story."}],
        "http://model.test/v1/chat/completions", "test-model", {}, "alice",
    )

    assert len(requests) == 1
    assert "A short story." in transcript
    assert approval is None
