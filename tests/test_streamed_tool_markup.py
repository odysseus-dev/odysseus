from src.agent_runtime.provider_stream import streamed_tool_markup_complete as _streamed_tool_markup_complete, streamed_tool_markup_starts as _streamed_tool_markup_starts
from src.tool_parsing import strip_tool_blocks


def test_dsml_tool_markup_is_complete_only_after_closing_tag():
    start = "<｜｜DSML｜｜tool_calls><｜｜DSML｜｜invoke name=\"host_shell\">"
    assert not _streamed_tool_markup_complete(start)
    assert _streamed_tool_markup_complete(start + "</｜｜DSML｜｜invoke>")


def test_dsml_tool_markup_strips_to_empty_visible_text():
    markup = (
        "<｜｜DSML｜｜tool_calls>"
        "<｜｜DSML｜｜invoke name=\"host_shell\">"
        "<｜｜DSML｜｜parameter name=\"command\" string=\"true\">pwd"
        "</｜｜DSML｜｜parameter>"
        "</｜｜DSML｜｜invoke>"
        "</｜｜DSML｜｜tool_calls>"
    )
    assert strip_tool_blocks(markup, skip_fenced=True) == ""


def test_bare_less_than_and_comparison_operators_false_alarm_recognition():
    # A bare "<" starts buffering because it could be a tool-call tag prefix like "<tool_call>"
    assert _streamed_tool_markup_starts(' <')
    assert _streamed_tool_markup_starts('x <')
    assert _streamed_tool_markup_starts('<tool_call')
    assert _streamed_tool_markup_starts('<invoke')

    # Once subsequent characters arrive and cannot become a tool-call tag, false alarm is detected
    assert not _streamed_tool_markup_starts(' < 2')
    assert not _streamed_tool_markup_starts('x < 2')
    assert not _streamed_tool_markup_starts('len(items) < 2')
    assert not _streamed_tool_markup_starts(' < 2:')
    assert not _streamed_tool_markup_starts('x <= y')
    assert not _streamed_tool_markup_starts('a < b')


