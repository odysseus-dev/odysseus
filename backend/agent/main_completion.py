"""Main-engine terminal candidates from completed domain operations.

Eligibility, evidence authority, event emission and lifecycle transitions stay
with the main engine and its existing completion gate.
"""
from __future__ import annotations
import re

from src.tool_capabilities import tool_result_is_successful


def _latest_email_action_needs_followup(user_text: str, tool_records: list[dict]) -> bool:
    """Return true when list_emails is only a locator for a requested action."""
    text = user_text or ""
    if not re.search(r"\b(?:latest|last|newest|most recent)\b", text, re.IGNORECASE):
        return False
    if not re.search(
        r"\b(?:open|read|show|display|view|draft|write|compose|reply|respond|send|archive|delete|trash|remove)\b",
        text,
        re.IGNORECASE,
    ):
        return False
    for record in tool_records or []:
        if record.get("tool_name") not in {"list_emails", "mcp__email__list_emails"}:
            continue
        result = record.get("result") or {}
        if tool_result_is_successful(result):
            return True
    return False


def collection_followup_reason(
    user_text, records, *, latest_email_needs_followup=_latest_email_action_needs_followup,
):
    """Identify observations that require further action or evidence synthesis."""
    if latest_email_needs_followup(user_text, records):
        return "email_locator"
    if any(record.get("tool_name") == "web_search" for record in records or []):
        return "web_evidence"
    if any(
        record.get("tool_name") == "manage_calendar"
        and (
            str(((record.get("result") or {}).get("response") or "")).startswith("Found ")
            or "list_events" in str(record.get("content") or "").lower()
            or '"list"' in str(record.get("content") or "").lower()
        )
        for record in records or []
    ):
        return "calendar_evidence"
    return ""


