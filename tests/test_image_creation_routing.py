import pytest
from src.turn_contract import requested_capabilities, selected_tools_for_request, resolve_turn_contract
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.tool_policy import ToolPolicy


def test_image_revision_uses_edit_contract_not_fresh_generation():
    history = [{'role': 'assistant', 'metadata': {'tool_events': [
        {'tool': 'generate_image', 'exit_code': 0, 'image_id': 'source-image'}
    ]}}]
    for prompt in ['Add another cow', 'Make it brighter', 'Remove the fence', 'Change the sky to blue']:
        capabilities = requested_capabilities(prompt, history)
        assert capabilities == {'image_editing'}
        contract = resolve_turn_contract(capabilities=capabilities, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy(), message=prompt)
        assert 'edit_image' in contract.required
        assert 'generate_image' not in contract.offered
    assert requested_capabilities('Make a new image of a cat', history) == {'image_generation'}
    assert 'image_editing' not in requested_capabilities('Create a task to add another cow', history)
    assert 'image_editing' not in requested_capabilities('Add another cow', history + [{'role': 'assistant', 'content': 'Unrelated answer'}])


def test_uploaded_image_edit_is_not_ocr_or_description():
    assert requested_capabilities('Make more realistic', image_attachment=True) == {'image_editing'}
    assert 'image_editing' not in requested_capabilities('Describe this image', image_attachment=True)
    assert 'image_editing' not in requested_capabilities('Make sense of this image', image_attachment=True)
    assert requested_capabilities('Make a new image of a cat', image_attachment=True) == {'image_generation'}


@pytest.mark.parametrize('prompt', [
    'can you make a youtube thumbnail for title releasing my own ai',
    'Generate an illustration of a city', 'Draw a logo for my bakery',
    'Make an image about email', 'Create a poster about writing documents',
    'Make an. Image of a cow', 'Make a, picture of a cow',
    'Makes image of a cow', 'Draws a picture of a cow',
])
def test_explicit_visual_creation_routes_to_generator(prompt):
    assert requested_capabilities(prompt) == {'image_generation'}
    assert selected_tools_for_request(prompt) == {'generate_image'}


@pytest.mark.parametrize('prompt', [
    'Draft an email about a thumbnail', 'Write a document about image generation',
    'Create a task to generate images daily', 'Create a note about drawing a logo',
    'Explain how to make a thumbnail', 'Do not generate an image',
    'Find an image of a cow', 'Search for a picture of a cow',
    'Describe this image of a cow', 'Write a note about an image of a cow',
])
def test_other_creation_does_not_expose_generator(prompt):
    assert 'image_generation' not in requested_capabilities(prompt)
    assert 'generate_image' not in (selected_tools_for_request(prompt) or ())


def test_image_with_explicit_document_insertion():
    prompt = 'Make an illustration and insert it into this document'
    assert requested_capabilities(prompt) == {'image_generation', 'documents'}
    assert selected_tools_for_request(prompt) == {'generate_image', 'update_document'}


def test_disabled_generation_is_not_restored():
    contract = resolve_turn_contract(capabilities={'image_generation'}, schemas=FUNCTION_TOOL_SCHEMAS,
        policy=ToolPolicy(disabled_tools={'generate_image'}), selected_tools={'generate_image'},
        required_tools={'generate_image'}, message='Make an image')
    assert 'generate_image' not in contract.offered


@pytest.mark.asyncio
@pytest.mark.parametrize('incognito', [False, True])
@pytest.mark.parametrize('exit_code', [None, 0])
async def test_generation_dispatch_uses_owner_aware_backend(monkeypatch, exit_code, incognito):
    from types import SimpleNamespace
    from src import ai_interaction, tool_execution
    from src.agent_runtime.journal import ActionJournal, bind_journal
    from tests.runtime_evidence_helpers import server_authorized_executor
    execute = server_authorized_executor(tool_execution.execute_tool_block)
    calls = []
    async def generate(content, **kwargs):
        calls.append((content, kwargs))
        result = {'image_url': '/api/generated-image/test.png', 'image_id': 'test'}
        if exit_code is not None:
            result['exit_code'] = exit_code
        return result
    async def legacy(*args, **kwargs):
        pytest.fail('Native generation must not use the ownerless MCP adapter')
    monkeypatch.setattr(ai_interaction, 'do_generate_image', generate)
    monkeypatch.setattr(tool_execution, '_call_mcp_tool', legacy)
    monkeypatch.setattr(tool_execution, '_owner_is_admin', lambda owner: True)
    block = SimpleNamespace(tool_type='generate_image', content='{"prompt":"A city"}')
    journal = ActionJournal()
    with bind_journal(journal):
        _, denied = await execute(block, owner='pewds', session_id='fixture',
            disabled_tools={'generate_image'}, security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT)
        _, result = await execute(block, owner='pewds', session_id='fixture',
            client_runtime_context={'web_ui_state': {'incognito': incognito}},
            security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT)
    assert denied['exit_code'] != 0
    assert journal.actions[0].execution_id is None
    assert not journal.actions[0].outcome['authoritative']
    assert journal.actions[1].execution_id is not None
    assert journal.actions[1].outcome['authoritative']
    assert journal.actions[1].outcome['success']
    assert result['image_id'] == 'test'
    assert calls == [(block.content, {'owner': 'pewds', 'session_id': 'fixture', **({'incognito': True} if incognito else {})})]
