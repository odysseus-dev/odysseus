"""Opening a page returns its links and buttons, so the next step can use them."""
import json

import pytest

from src.agent_tools import web_tools_prewave3 as browser_tools


@pytest.mark.parametrize("action, arguments", [
    ("open", {"url": "https://example.com"}), ("press", {"key": "Enter"}), ("click", {"ref": "e1"})])
async def test_the_page_comes_back_with_the_action(monkeypatch, tmp_path, action, arguments):
    cli = tmp_path / "agent-browser"
    cli.write_text("#!/bin/sh\necho Done\n")
    cli.chmod(0o700)
    monkeypatch.setenv("AGENT_BROWSER_BIN", str(cli))
    monkeypatch.setenv("AGENT_BROWSER_SOCKET_DIR", str(tmp_path / "run"))
    monkeypatch.setattr("src.url_safety.check_outbound_url", lambda *_a, **_k: (True, ""))
    tool = browser_tools.PrivateBrowserTool()

    async def page(*_args, **_kwargs):
        return '- link "Learn more" [ref=e1]', ""

    async def no_picture(*_args, **_kwargs):
        return None

    monkeypatch.setattr(tool, "_capture_post_click_state", page)
    monkeypatch.setattr(tool, "_capture_screenshot", no_picture)
    result = await tool.execute(json.dumps({"action": action, **arguments}), {"session_id": "s", "owner": "alice"})
    assert "[ref=e1]" in result["output"], result


LINKS = "\n".join(f'- link "A story about the harbour {n}" [ref=e{n}]' for n in range(1, 12))


@pytest.mark.parametrize("args, output, enough", [
    ({"action": "open"}, LINKS, True),
    ({"action": "click"}, LINKS, True),
    ({"action": "open"}, '- link "Play" [ref=e1]', False),  # a game or a map: the picture says more
    ({"action": "screenshot"}, LINKS, False),
])
def test_the_model_gets_the_picture_only_when_the_text_says_little(args, output, enough):
    from src.clean_agent_preview import page_text_is_enough

    assert page_text_is_enough("private_browser", args, {"output": output, "images": [{"data": "x" * 999}]}) is enough
    assert page_text_is_enough("inspect_media", args, {"output": output}) is False


def test_layout_lines_do_not_push_out_the_content():
    from src.browser_observation import compact_browser_observation

    page = "\n".join(
        f'- listitem [level=1]\n  - paragraph\n    - link "Book {n}" [ref=e{n}]\n      - StaticText "Book {n}"\n'
        f'    - StaticText ""\n    - StaticText "£{n}.99"' for n in range(1, 120))
    page += '\n- StaticText "$"\n- StaticText "7"\n- StaticText "7"'
    shown = compact_browser_observation({"output": json.dumps({"snapshot": page})})
    assert shown.endswith('- "$"\n- "7"\n- "7"')
    assert 'link "Book 119" [ref=e119]' in shown and "£119.99" in shown
    assert "listitem" not in shown and "shortened" not in shown


def test_a_page_cut_short_keeps_its_picture():
    from src.clean_agent_preview import page_text_is_enough

    page = "\n".join(f'- link "A long story about the harbour {n}" [ref=e{n}]' for n in range(1, 900))
    assert page_text_is_enough("private_browser", {"action": "open"}, {"output": json.dumps({"snapshot": page})}) is False


@pytest.mark.parametrize("arguments, pressed", [
    ({"key": "Enter"}, "Enter"), ({"selector": "@e5", "key": "Enter"}, "Enter"), ({"target": "Escape"}, "Escape")])
def test_press_sends_the_key(arguments, pressed):
    command, _stdin, error = browser_tools.PrivateBrowserTool()._command_for_action(["cli"], "press", arguments)
    assert (command, error) == (["cli", "press", pressed], None)
