"""A refused curl or requests call names only web tools that the turn offers."""
import pytest

from src.agent_runtime.effects import producer_facts
from src.agent_tools.subprocess_tools import BashTool, PythonTool
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import bind_turn_contract, resolve_turn_contract

CALLS = [
    (BashTool, "curl https://example.test/report.pdf -o r.pdf"),
    (BashTool, "wget https://example.test/a"),
    (PythonTool, "import requests\nrequests.get('https://example.test/a')"),
]
WEB_TOOLS = {"pdf_extract", "web_fetch", "web_search"}


def _named(result):
    return {name for name in WEB_TOOLS if name in result["error"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,content", CALLS)
@pytest.mark.parametrize("offered", [{"web_fetch"}, set()])
async def test_advice_names_only_offered_tools(tool, content, offered):
    schemas = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] in offered | {"bash", "python"}]
    contract = resolve_turn_contract(
        capabilities={"shell_files"} | ({"search_browser"} if offered else set()),
        schemas=schemas, policy=ToolPolicy())
    with bind_turn_contract(contract):
        result = await tool().execute(content, {})
    assert result["exit_code"] == 1
    assert _named(result) == offered


@pytest.mark.asyncio
async def test_without_a_contract_every_web_tool_is_named_and_the_refusal_is_no_denial():
    result = await BashTool().execute(CALLS[0][1], {})
    assert _named(result) == WEB_TOOLS
    assert not producer_facts(result).failure_kind.endswith("_denied")
