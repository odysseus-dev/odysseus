"""Project server-registered tools into a canonical provider inventory."""
import copy

from src.tool_schemas import FUNCTION_TOOL_SCHEMAS


def _own_facts(declared, owner):
    """What only this installation knows and the model needs to use a tool well, per tool."""
    from src.document_writing_style import document_style_for_owner
    from src.integrations import describe_integrations

    facts = {}
    if 'api_call' in declared:
        facts['api_call'] = 'Available integrations:\n\n' + describe_integrations()
    writer = next((tool for tool in ('create_document', 'update_document', 'edit_document') if tool in declared), None)
    if writer and (style := document_style_for_owner(owner)):
        facts[writer] = ('The user has saved a writing style. Follow it whenever you write or revise prose in a '
                         'document, with any document tool, but not for code, data or email greetings and '
                         'signatures. The style:\n\n' + style)
    return facts


def _with_fact(schema, fact):
    schema = copy.deepcopy(schema)
    schema['function']['description'] += '\n\n' + fact
    return schema


def registered_schemas(authority):
    from src.tool_utils import get_mcp_manager

    schemas = list(FUNCTION_TOOL_SCHEMAS)
    declared = {grant.tool for grant in authority.grants} | authority.approvable
    facts = _own_facts(declared, authority.owner)
    schemas = [_with_fact(s, facts[s['function']['name']]) if s['function']['name'] in facts else s for s in schemas]
    declared = {name for name in declared if name.startswith('mcp__')}
    if declared and not authority.disable_mcp and not authority.block_all:
        manager = get_mcp_manager()
        if manager is not None:
            from src.tool_utils import load_mcp_disabled_map

            schemas.extend(schema for schema in manager.get_all_openai_schemas(load_mcp_disabled_map())
                           if schema['function']['name'] in declared)
    return schemas
