"""The debug block shows search setup and environment to administrators only."""

import pytest
from fastapi import HTTPException

import app as app_module


@pytest.mark.asyncio
async def test_search_setup_and_environment_are_for_administrators(monkeypatch):
    monkeypatch.setattr(app_module, "require_admin", lambda request: None)
    everything = await app_module.get_debug_info(None)
    assert {"app", "search", "harness"} == set(everything)

    def refuse(request):
        raise HTTPException(403, "Admin only")

    monkeypatch.setattr(app_module, "require_admin", refuse)
    assert await app_module.get_debug_info(None) == {"app": everything["app"]}
