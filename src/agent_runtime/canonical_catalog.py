"""Project server-registered tools into a canonical provider inventory."""
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS


def registered_schemas(authority):
    from src.tool_utils import get_mcp_manager

    schemas = list(FUNCTION_TOOL_SCHEMAS)
    declared = {grant.tool for grant in authority.grants} | authority.approvable
    declared = {name for name in declared if name.startswith('mcp__')}
    if declared and not authority.disable_mcp and not authority.block_all:
        manager = get_mcp_manager()
        if manager is not None:
            from src.tool_utils import load_mcp_disabled_map

            schemas.extend(schema for schema in manager.get_all_openai_schemas(load_mcp_disabled_map())
                           if schema['function']['name'] in declared)
    return schemas
