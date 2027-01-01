import jsonschema
import pytest

from src.tool_schemas import (
    FUNCTION_TOOL_SCHEMAS,
    function_call_to_tool_block,
    normalize_native_function_args,
    normalized_native_function_argument_error,
)
import json


def test_inspect_media_schema_matches_twelve_page_runtime_limit() -> None:
    schema = next(
        item["function"]
        for item in FUNCTION_TOOL_SCHEMAS
        if item["function"]["name"] == "inspect_media"
    )
    variants = schema["parameters"]["properties"]["pages"]["oneOf"]
    page_list = next(item for item in variants if item["type"] == "array")
    assert page_list["maxItems"] == 12


def test_host_shell_repairs_legacy_test_action_shape() -> None:
    block = function_call_to_tool_block(
        "host_shell",
        '{"action":"pytest","path":"tests/test_host_patch.py"}',
    )

    assert block is not None
    assert block.tool_type == "host_shell"
    assert block.content == '{"action": "pytest", "path": "tests/test_host_patch.py", "command": "pytest -q -- tests/test_host_patch.py"}'


def test_host_shell_rejects_unknown_action_shape() -> None:
    block = function_call_to_tool_block(
        "host_shell",
        '{"action":"delete_everything","path":"."}',
    )

    assert block is None


def test_native_tool_parse_errors_do_not_log_private_arguments(caplog):
    private_marker = "private-draft-fixture"
    malformed = '{"body":"' + private_marker
    assert function_call_to_tool_block("send_email", malformed) is None
    assert function_call_to_tool_block("send_email", json.dumps([private_marker])) is None

    assert "Failed to parse function call arguments" in caplog.text
    assert "Rejecting non-object email function call arguments" in caplog.text
    assert private_marker not in caplog.text


def test_strict_json_violations_do_not_log_the_model_supplied_name(caplog):
    # The strict JSON check runs before the name is known to be a tool, so
    # the name is model text and stays out of the log like the arguments.
    private_marker = "private-name-fixture"
    assert function_call_to_tool_block(private_marker, '{"path":"a","path":"b"}') is None

    assert "Rejecting strict JSON contract violation" in caplog.text
    assert private_marker not in caplog.text


def test_web_search_native_command_arg_repairs_to_query_before_required_check() -> None:
    block = function_call_to_tool_block(
        "web_search",
        '{"command":"PISA 2022 OECD report Japan Sweden scores mathematics reading science"}',
    )

    assert block is not None
    assert block.tool_type == "web_search"
    assert block.content == "PISA 2022 OECD report Japan Sweden scores mathematics reading science"


def test_web_search_native_query_wins_over_redundant_tool_name_command() -> None:
    block = function_call_to_tool_block(
        "web_search",
        '{"command":"web_search","query":"gpt-4 official source site:openai.com","time_filter":"year"}',
    )

    assert block is not None
    assert block.tool_type == "web_search"
    assert json.loads(block.content) == {
        "query": "gpt-4 official source site:openai.com",
        "time_filter": "year",
    }


def test_create_document_human_language_code_does_not_pollute_body() -> None:
    block = function_call_to_tool_block(
        "create_document",
        '{"title":"Repair Notes","language":"en","content":"The harness is fixed."}',
    )

    assert block is not None
    assert block.tool_type == "create_document"
    assert json.loads(block.content) == {"title": "Repair Notes", "content": "The harness is fixed."}


def test_web_search_native_q_arg_repairs_to_query_before_required_check() -> None:
    block = function_call_to_tool_block("web_search", '{"q":"latest Apple Mac mini specs"}')

    assert block is not None
    assert block.tool_type == "web_search"
    assert block.content == "latest Apple Mac mini specs"


def test_web_fetch_native_command_arg_repairs_to_url_before_required_check() -> None:
    block = function_call_to_tool_block("web_fetch", '{"command":"https://www.apple.com/mac-mini/"}')

    assert block is not None
    assert block.tool_type == "web_fetch"
    assert json.loads(block.content)["url"] == "https://www.apple.com/mac-mini/"


def test_inspect_media_native_legacy_paths_alias_repairs_to_path() -> None:
    block = function_call_to_tool_block(
        "inspect_media",
        '{"paths":"[\\"/workspace/fixtures/market_archive.mp4\\"]","frames":20}',
    )

    assert block is not None
    assert block.tool_type == "inspect_media"
    assert json.loads(block.content)["path"] == "/workspace/fixtures/market_archive.mp4"


def test_inspect_media_single_clip_export_shape_normalizes_before_schema_validation() -> None:
    schema = next(
        item for item in FUNCTION_TOOL_SCHEMAS
        if item["function"]["name"] == "inspect_media"
    )
    raw = {
        "path": "/workspace/fixtures/market_archive.mp4",
        "exports": [{
            "start": "00:00:10",
            "end": "00:00:16",
            "output_path": "/workspace/clip.mp4",
        }],
    }

    tool_type, normalized = normalize_native_function_args("inspect_media", raw)

    assert tool_type == "inspect_media"
    assert normalized == {
        "path": "/workspace/fixtures/market_archive.mp4",
        "start": "00:00:10",
        "end": "00:00:16",
        "output_path": "/workspace/clip.mp4",
    }
    jsonschema.validate(normalized, schema["function"]["parameters"])


def test_inspect_media_json_encoded_single_clip_export_normalizes() -> None:
    tool_type, normalized = normalize_native_function_args(
        "inspect_media",
        {
            "path": "/workspace/fixtures/market_archive.mp4",
            "exports": json.dumps([{
                "start": "10",
                "end": "16",
                "output_path": "/workspace/clip.mp4",
            }]),
        },
    )

    assert tool_type == "inspect_media"
    assert normalized["start"] == "10"
    assert normalized["end"] == "16"
    assert normalized["output_path"] == "/workspace/clip.mp4"
    assert "exports" not in normalized


def test_inspect_media_rejects_still_export_without_timestamp() -> None:
    block = function_call_to_tool_block(
        "inspect_media",
        json.dumps({
            "path": "/workspace/fixtures/video.mp4",
            "exports": [{
                "output_path": "/workspace/frame.png",
                "type": "diagram",
            }],
        }),
    )

    assert block is None


def test_read_file_binary_visual_media_routes_to_inspect_media() -> None:
    block = function_call_to_tool_block(
        "read_file",
        '{"path":"/workspace/fixtures/market_archive.mp4"}',
    )

    assert block is not None
    assert block.tool_type == "inspect_media"
    assert json.loads(block.content) == {
        "path": "/workspace/fixtures/market_archive.mp4",
    }


def test_read_file_text_and_structured_documents_remain_read_file() -> None:
    for path in ("/workspace/notes.txt", "/workspace/report.pdf"):
        block = function_call_to_tool_block("read_file", json.dumps({"path": path}))
        assert block is not None
        assert block.tool_type == "read_file"
        assert block.content == path


def test_common_directory_listing_aliases_route_to_ls() -> None:
    for name in ("list_files", "list_directory"):
        block = function_call_to_tool_block(name, '{"path":"/workspace/fixtures"}')
        assert block is not None
        assert block.tool_type == "ls"
        assert json.loads(block.content) == {"path": "/workspace/fixtures"}


def test_truncated_readonly_media_call_keeps_complete_segments() -> None:
    arguments = (
        '{"path":"/workspace/fixtures/video.mp4","segments":['
        '{"start":"00:00:00","end":"00:00:15"},'
        '{"start":"00:00:15","end":"00:00:30"}],'
        '"fr\n</parameter":'
    )

    block = function_call_to_tool_block("inspect_media", arguments)

    assert block is not None
    assert block.tool_type == "inspect_media"
    assert json.loads(block.content) == {
        "path": "/workspace/fixtures/video.mp4",
        "segments": [
            {"start": "00:00:00", "end": "00:00:15"},
            {"start": "00:00:15", "end": "00:00:30"},
        ],
    }


def test_truncated_media_mutation_call_remains_fail_closed() -> None:
    arguments = (
        '{"path":"/workspace/fixtures/video.mp4",'
        '"output_path":"/workspace/clip.mp4","start":"0","end":"5",'
        '"broken":'
    )

    assert function_call_to_tool_block("inspect_media", arguments) is None


def test_missing_still_timestamp_has_actionable_semantic_error() -> None:
    tool_type, arguments = normalize_native_function_args("inspect_media", {
        "path": "/workspace/fixtures/video.mp4",
        "exports": [{
            "output_path": "/workspace/floorplan.png",
            "type": "diagram",
        }],
    })

    error = normalized_native_function_argument_error(tool_type, arguments)

    assert error is not None
    assert "explicit timestamp plus output_path" in error
    assert "write_file or python" in error


@pytest.mark.parametrize(("tool", "aliased", "canonical"), [
    ("manage_calendar", {"action": "create", "summary": "Review"},
     {"action": "create_event", "summary": "Review"}),
    ("manage_notes", {"action": "create", "title": "Review"},
     {"action": "add", "title": "Review"}),
    ("update_plan", {"steps": [{"title": "Review", "status": "completed"}]},
     {"plan": "- [x] Review"}),
    ("todowrite", {"todos": [{"content": "Review", "status": "pending"}]},
     {"todos": [{"content": "Review", "status": "pending", "priority": "medium"}]}),
    ("apply_patch", {"patch": "patch fixture"}, {"patch_text": "patch fixture"}),
])
def test_supported_native_aliases_bind_to_same_exact_operation(tool, aliased, canonical):
    from src.agent_runtime.authority import ExactOperation
    from src.tool_schemas import function_call_to_tool_block, normalize_native_function_args

    name, normalized = normalize_native_function_args(tool, aliased)
    assert (name, normalized) == (tool, canonical)
    legacy = function_call_to_tool_block(tool, json.dumps(aliased))
    exact = function_call_to_tool_block(tool, json.dumps(canonical))
    assert ExactOperation.normalize(legacy.tool_type, legacy.content) == ExactOperation.normalize(
        exact.tool_type, exact.content)


@pytest.mark.parametrize(("tool", "args"), [
    ("update_plan", {"plan": "- [ ] Review", "steps": [{"title": "Review", "status": "completed"}]}),
    ("update_plan", {"steps": [{"title": "First\n- [x] Second", "status": "pending"}]}),
    ("apply_patch", {"patch_text": "first", "patch": "second"}),
])
def test_conflicting_native_aliases_are_refused(tool, args):
    from src.tool_schemas import normalize_native_function_args

    with pytest.raises(ValueError):
        normalize_native_function_args(tool, args)


def test_manage_tasks_schedule_fields_document_assistant_timezone_exception() -> None:
    schema = next(
        item["function"]
        for item in FUNCTION_TOOL_SCHEMAS
        if item["function"]["name"] == "manage_tasks"
    )
    props = schema["parameters"]["properties"]
    for field in ("cron_expression", "weekdays", "scheduled_time"):
        desc = props[field]["description"]
        assert "UTC" in desc
        assert "in <zone> time" in desc
