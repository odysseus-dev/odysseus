"""The token-usage rule for one model round.

A provider that reports usage gives real counts. Without a report the counts
are estimated, and that is recorded as `usage_source: "estimated"`: input from
the request messages that were actually sent, output as a quarter of the
characters received (reasoning included). Missing usage is never recorded as a
real zero.

The rule was written out twice in `stream_agent_loop`, once when finalizing a
round and once when building the terminal event of a failed direct turn. This
is the single definition.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence


def round_token_usage(
    *,
    has_real_usage: bool,
    real_input_tokens: int,
    real_output_tokens: int,
    request_messages: Sequence[dict],
    response: str,
    reasoning: str,
    estimate_tokens: Callable[[Sequence[dict]], int],
) -> tuple[int, int, str]:
    """Return (input_tokens, output_tokens, usage_source)."""
    if has_real_usage:
        return real_input_tokens, real_output_tokens, "real"
    return (
        estimate_tokens(request_messages),
        max(len(response + reasoning) // 4, 0),
        "estimated",
    )


def _usage_bucket(
    *,
    round_num: int,
    model: str,
    endpoint_id,
    endpoint_label,
    endpoint_cost_tracked,
    input_tokens: int,
    output_tokens: int,
    usage_source: str,
) -> dict:
    """Build non-secret usage attribution for one concrete Agent round."""

    bucket = {
        "round": round_num,
        "model": model,
        "endpoint_id": endpoint_id,
        "endpoint_label": endpoint_label,
        "input_tokens": max(int(input_tokens or 0), 0),
        "output_tokens": max(int(output_tokens or 0), 0),
        "usage_source": "real" if usage_source == "real" else "estimated",
    }
    # Persist the owner-resolved route classification so saved usage remains
    # stable even if the session later selects a different endpoint.
    if isinstance(endpoint_cost_tracked, bool):
        bucket["endpoint_cost_tracked"] = endpoint_cost_tracked
    return bucket

def _usage_bucket_summary(usage_buckets: list) -> dict:
    """Return aggregate token fields without losing per-route attribution."""

    if not usage_buckets:
        return {}
    input_tokens = sum(bucket.get("input_tokens", 0) or 0 for bucket in usage_buckets)
    output_tokens = sum(bucket.get("output_tokens", 0) or 0 for bucket in usage_buckets)
    sources = {bucket.get("usage_source") for bucket in usage_buckets}
    usage_source = next(iter(sources)) if len(sources) == 1 else "mixed"
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "usage_source": usage_source,
        "usage_buckets": [dict(bucket) for bucket in usage_buckets],
    }
