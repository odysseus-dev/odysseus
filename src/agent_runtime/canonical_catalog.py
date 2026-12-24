"""Project server-registered tools into a canonical provider inventory."""
import copy

from src.tool_schemas import FUNCTION_TOOL_SCHEMAS


def _naming_integrations(schema):
    """The model can only call an integration whose name and endpoints it knows."""
    from src.integrations import describe_integrations

    schema = copy.deepcopy(schema)
    schema['function']['parameters']['properties']['integration']['description'] = (
        'Name of the integration. Available:\n\n' + describe_integrations())
    return schema


def registered_schemas(authority):
    from src.tool_utils import get_mcp_manager

    schemas = list(FUNCTION_TOOL_SCHEMAS)
    declared = {grant.tool for grant in authority.grants} | authority.approvable
    if 'api_call' in declared:
        schemas = [_naming_integrations(s) if s['function']['name'] == 'api_call' else s for s in schemas]
    declared = {name for name in declared if name.startswith('mcp__')}
    if declared and not authority.disable_mcp and not authority.block_all:
        manager = get_mcp_manager()
        if manager is not None:
            from src.tool_utils import load_mcp_disabled_map

            schemas.extend(schema for schema in manager.get_all_openai_schemas(load_mcp_disabled_map())
                           if schema['function']['name'] in declared)
    return schemas
