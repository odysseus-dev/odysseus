"""The integration diagnostic must accept an explicitly owned inner stream."""

import pytest

from tests import manual_agent_runs_forwarding_probe as probe


@pytest.mark.asyncio
async def test_forwarding_probe_accepts_corrected_actual_wrapper():
    namespace = {}
    exec(
        "async def safe_stream():\n"
        "    try:\n"
        "        async with aclosing(stream_with_save()) as inner:\n"
        "            async for chunk in inner:\n"
        "                if _shutdown.is_shutting_down():\n"
        "                    break\n"
        "                yield chunk\n"
        "    finally:\n"
        "        _active_streams.pop(session, None)\n",
        namespace,
    )
    # Use the actual-wrapper path, with identical gating to the uncorrected route.
    result = await probe.run_case("corrected_actual_wrapper", namespace["safe_stream"], False)
    assert result["contract_met"]
    assert result["blocked_before_save_release"]
    assert result["at_terminal_observation"]["inner_saved"]
    assert result["after_explicit_cleanup"]["registry_runs"] == 0
    assert result["after_explicit_cleanup"]["subscriber_count"] == 0
