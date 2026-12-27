from src.tool_result_summaries import _memory_list_summary_from_tool_output
from src.tool_types import ToolBlock












def test_broad_memory_listing_keeps_bounded_reviewable_items():
    raw = (
        "Found 257 memory entries:\n\n"
        "- [fact] `a1` — private detail\n"
        "- [fact] `a2` — another detail\n"
        "- [preference] `b1` — hidden preference\n"
    )

    summary = _memory_list_summary_from_tool_output(raw)

    assert summary.startswith("Memory: 257 saved entries (fact 2, preference 1).")
    assert "- [fact a1](#memory-a1) — private detail" in summary
    assert "- [preference b1](#memory-b1) — hidden preference" in summary
    assert "...and 254 more saved memories." in summary
    assert "[Open Memory to browse all](#memory)" in summary


def test_compact_memory_listing_is_already_a_complete_summary():
    raw = "Memory: 257 saved entries (contact 9, fact 98, preference 63)."

    assert _memory_list_summary_from_tool_output(raw) == raw


