from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def native_resource_authority(tmp_path, monkeypatch):
    from tests.process_resource_helpers import install_native_authority
    from src.agent_runtime import process_resources
    from src import containment
    workspace = tmp_path / "native-workspace"
    workspace.mkdir()
    control = tmp_path.parent / (tmp_path.name + "-control")
    monkeypatch.setattr(process_resources, "_LAUNCH_DIR", control / "launches")
    monkeypatch.setattr(containment, "_store_path", lambda: control / "grants.json")
    install_native_authority(monkeypatch, workspace)


def test_write_file_rejects_svg_markup_under_raster_extension(tmp_path):
    import asyncio
    import json

    from src.agent_tools.filesystem_tools import WriteFileTool
    from src.tool_execution import _active_workspace

    token = _active_workspace.set(str(tmp_path))
    try:
        result = asyncio.run(WriteFileTool().execute(json.dumps({
            "path": "/workspace/floorplan.png",
            "content": '<svg xmlns="http://www.w3.org/2000/svg"/>',
        }), {}))
    finally:
        _active_workspace.reset(token)

    assert result["exit_code"] == 1
    assert result["artifact_format_error"] is True
    assert "inspect_media" in result["error"]
    assert not (tmp_path / "floorplan.png").exists()


def test_local_media_browser_render_intent_is_narrow():
    from src.agent_loop import _local_media_needs_browser_render

    assert _local_media_needs_browser_render(
        "View /workspace/fixtures/image.png, recreate the webpage in HTML, "
        "then render the generated HTML as an image and save as /workspace/output.png."
    )
    assert not _local_media_needs_browser_render(
        "Inspect /workspace/fixtures/image.png and describe the layout."
    )
    assert not _local_media_needs_browser_render(
        "Inspect /workspace/fixtures/video.mp4 and export a still image."
    )


def test_pdf_extract_accepts_task_local_pdf_path(tmp_path):
    import asyncio
    from unittest.mock import patch

    from src.agent_tools.web_tools import PdfExtractTool
    from src.tool_execution import _active_workspace

    local_pdf = tmp_path / "fixtures" / "paper.pdf"
    local_pdf.parent.mkdir()
    local_pdf.write_bytes(b"%PDF-local-test")
    token = _active_workspace.set(str(tmp_path))
    try:
        with patch.object(
            PdfExtractTool,
            "_positioned_table_evidence",
            return_value="Table 3 local evidence",
        ):
            result = asyncio.run(PdfExtractTool().execute(
                '{"url":"/workspace/fixtures/paper.pdf","query":"Table 3"}',
                {},
            ))
    finally:
        _active_workspace.reset(token)
    assert result == {
        "output": "Source: /workspace/fixtures/paper.pdf\n\nTable 3 local evidence",
        "exit_code": 0,
    }


def test_pdf_extract_accepts_confined_physical_file_uri(tmp_path):
    import asyncio
    import json
    from unittest.mock import patch

    from src.agent_tools.web_tools import PdfExtractTool
    from src.tool_execution import _active_workspace

    local_pdf = tmp_path / "fixtures" / "report with spaces.pdf"
    local_pdf.parent.mkdir()
    local_pdf.write_bytes(b"%PDF-local-test")
    token = _active_workspace.set(str(tmp_path))
    try:
        with patch.object(
            PdfExtractTool,
            "_positioned_table_evidence",
            return_value="Focused local evidence",
        ):
            result = asyncio.run(PdfExtractTool().execute(json.dumps({
                "url": local_pdf.as_uri(),
                "query": "focused evidence",
            }), {}))
    finally:
        _active_workspace.reset(token)

    assert result == {
        "output": (
            "Source: /workspace/fixtures/report with spaces.pdf\n\n"
            "Focused local evidence"
        ),
        "exit_code": 0,
    }
    assert PdfExtractTool._local_pdf_path("file:///etc/passwd") is None


def test_native_runtime_context_can_cap_endpoint_context_budget():
    # The route request trimming moved out of agent_loop into agent_runtime.
    source = (
        Path(__file__).parents[1] / "src" / "agent_runtime" / "route_request.py"
    ).read_text()
    assert '(client_runtime_context or {}).get("model_context_window")' in source
    assert "min(candidate_context, runtime_context_window)" in source


def test_pdf_bibliography_evidence_preserves_columns_and_filters_arxiv_entries():
    from src.agent_tools.web_tools import PdfExtractTool

    pages = [
        (1, "Introduction\nA citation-heavy body page.", "Related work"),
        (
            2,
            "Acknowledgments\nThanks.\nReferences\n"
            "[1] Alpha. First preprint. arXiv preprint, abs/2401.00001, 2024.\n"
            "[2] Beta. Published in ICML, 2024.",
            "[3] Gamma. Another work. ArXiv preprint, abs/2402.00002, 2024.",
        ),
        (
            3,
            "[4] Delta. Journal article, 2023.",
            "[5] Epsilon. Late matching work. arXiv:2403.00003, 2024.",
        ),
    ]

    evidence = PdfExtractTool._bibliography_evidence(
        pages, "Find all references listed as arXiv preprints"
    )

    assert "3 arXiv/preprint entries" in evidence
    assert "[1] Alpha" in evidence
    assert "[3] Gamma" in evidence
    assert "[5] Epsilon" in evidence
    assert "[2] Beta" not in evidence
    assert "Acknowledgments" not in evidence


def test_pdf_bibliography_evidence_does_not_override_unrelated_queries():
    from src.agent_tools.web_tools import PdfExtractTool

    pages = [(7, "References\n[1] Alpha. arXiv preprint.", "")]

    assert PdfExtractTool._bibliography_evidence(pages, "Extract Table 3") == ""


def test_pdf_bibliography_evidence_honors_requested_reference_range():
    from src.agent_tools.web_tools import PdfExtractTool

    pages = [(
        9,
        "References\n[29] Alpha. Earlier work.\n[30] Beta. Earlier work.\n"
        "[31] Gamma. Target work.\n[32] Delta. Target work.",
        "[33] Epsilon. Target work.\n[34] Zeta. Later work.",
    )]

    evidence = PdfExtractTool._bibliography_evidence(
        pages, "Extract references [31] through [33]"
    )

    assert "reference entries 31-33" in evidence
    assert "[31] Gamma" in evidence
    assert "[32] Delta" in evidence
    assert "[33] Epsilon" in evidence
    assert "[30] Beta" not in evidence
    assert "[34] Zeta" not in evidence


def test_ffmpeg_media_transform_is_classified_as_workspace_mutation():
    from src.agent_evidence import command_has_mutation_effect

    assert command_has_mutation_effect(
        "ffmpeg -i /workspace/fixtures/video.mp4 -filter:v setpts=0.5*PTS "
        "-filter:a atempo=2 /workspace/chase_2x.mp4"
    )
    assert command_has_mutation_effect(
        "sox /workspace/fixtures/audio.wav /workspace/audio_2x.wav tempo 2"
    )


def test_combined_web_workspace_request_keeps_native_writers(monkeypatch, tmp_path):
    from backend.agent.capabilities import filter_schemas
    from src.agent_runtime.authority import create_request_authority
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

    monkeypatch.setattr("src.agent_runtime.authority.owner_is_admin_or_single_user", lambda _: True)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda _: True)
    authority = create_request_authority(
        "Search the web for a recipe and save it to /workspace/recipe.md.",
        owner="alice", session_id="fixture", workspace=str(tmp_path), execution_allowed=True,
        canonical_catalog=True,
    )
    names = {schema["function"]["name"] for schema in filter_schemas(FUNCTION_TOOL_SCHEMAS, authority)}
    assert {"web_search", "read_file", "write_file"} <= names


def test_web_fetch_focused_passages_keeps_matching_context():
    from src.agent_tools.web_tools import WebFetchTool

    text = "\n".join([*(f"noise {i}" for i in range(30)), "DocVQA 96.4 ChartQA 89.5", *(f"tail {i}" for i in range(30))])
    focused = WebFetchTool._focused_passages(text, "DocVQA, ChartQA", 2000)
    assert "DocVQA 96.4 ChartQA 89.5" in focused
    assert "noise 0" not in focused


def test_web_fetch_focused_passages_tokenizes_natural_query():
    from src.agent_tools.web_tools import WebFetchTool

    text = "intro\nDocVQA 96.4 ChartQA 89.5 TextVQA 83.5\nfooter"
    focused = WebFetchTool._focused_passages(
        text,
        "DocVQA ChartQA TextVQA benchmark table evaluation scores Qwen2.5-VL-72B",
        2000,
    )
    assert "DocVQA 96.4" in focused


def test_web_fetch_one_large_match_cannot_hide_later_exact_table():
    from src.agent_tools.web_tools import WebFetchTool

    broad = "Qwen " + ("noise 12.3 " * 2000)
    exact = "Qwen DocVQA 96.4 ChartQA 89.5 TextVQA 83.5"
    text = "\n".join([broad, *(f"gap {i}" for i in range(40)), exact])
    focused = WebFetchTool._focused_passages(
        text, "Qwen DocVQA ChartQA TextVQA", 12000
    )
    assert exact in focused


def test_web_fetch_windows_one_line_arxiv_html_around_exact_table_row():
    from src.agent_tools.web_tools import WebFetchTool

    text = (
        "abstract GPT-4o " + ("background prose " * 1200)
        + " LLaVA-Onevision | 83.5 | 56.4 | 3.75 | 46.7 | 58.4 | 58.0 | 5.09 "
        + " GPT-4o | 83.7 | 68.8 | 4.94 | 42.9 | 47.8 | 57.1 | 6.80"
    )
    focused = WebFetchTool._focused_passages(
        text, "GPT-4o LLaVA-Onevision TR AR NQA ER PQA AO AC", 12000
    )
    assert "LLaVA-Onevision | 83.5" in focused
    assert "GPT-4o | 83.7" in focused


def test_read_file_url_is_routed_to_native_web_fetch():
    from src.tool_schemas import function_call_to_tool_block

    block = function_call_to_tool_block(
        "read_file", '{"path":"https://arxiv.org/pdf/2502.13923"}'
    )
    assert block.tool_type == "web_fetch"
    assert "https://arxiv.org/pdf/2502.13923" in block.content


def test_local_html_web_fetch_is_routed_to_native_browser():
    import json

    from src.tool_schemas import function_call_to_tool_block

    block = function_call_to_tool_block(
        "web_fetch", '{"url":"file:///workspace/output.html"}'
    )

    assert block.tool_type == "private_browser"
    assert json.loads(block.content) == {
        "action": "open",
        "url": "file:///workspace/output.html",
    }


def test_workspace_alias_resolves_inside_active_workspace(tmp_path):
    from src.tool_execution import _resolve_tool_path_in_workspace

    assert _resolve_tool_path_in_workspace(str(tmp_path), "/workspace/result.csv") == str(tmp_path / "result.csv")


def test_pdf_extract_requires_focus_and_reuses_native_fetch():
    import asyncio
    from unittest.mock import AsyncMock, patch

    from src.agent_tools.web_tools import PdfExtractTool, WebFetchTool

    expected = {"output": "Source: test\nDocVQA 96.4", "exit_code": 0}
    with patch.object(WebFetchTool, "execute", new=AsyncMock(return_value=expected)) as fetch:
        result = asyncio.run(PdfExtractTool().execute(
            '{"url":"https://example.test/paper.pdf","query":"Qwen DocVQA"}',
            {},
        ))
    assert result["exit_code"] == 0
    assert "Align row values to the full column header" in result["output"]
    forwarded = fetch.await_args.args[0]
    assert '"full": true' in forwarded
    assert '"query": "Qwen DocVQA"' in forwarded


def test_pdf_extract_uses_official_arxiv_html_companion():
    import asyncio
    from unittest.mock import AsyncMock, patch

    from src.agent_tools.web_tools import PdfExtractTool, WebFetchTool

    assert PdfExtractTool._arxiv_html_url(
        "https://arxiv.org/pdf/2406.04264v3#page=13"
    ) == "https://arxiv.org/html/2406.04264v3"

    html = {
        "output": "LLaVA-Onevision | 83.5 | 56.4 | 3.75",
        "exit_code": 0,
    }
    with (
        patch.object(
            PdfExtractTool,
            "_positioned_table_evidence",
            return_value="GPT-4o | 83.7 | 68.8 | 4.94",
        ),
        patch.object(WebFetchTool, "execute", new=AsyncMock(return_value=html)) as fetch,
    ):
        result = asyncio.run(PdfExtractTool().execute(
            '{"url":"https://arxiv.org/pdf/2406.04264",'
            '"query":"GPT-4o LLaVA-Onevision TR AR NQA"}',
            {},
        ))

    assert result["exit_code"] == 0
    assert "LLaVA-Onevision | 83.5" in result["output"]
    assert "GPT-4o | 83.7" in result["output"]
    assert "skip those columns" in result["output"]
    assert fetch.await_count == 2
    focused_queries = {
        __import__("json").loads(call.args[0])["query"]
        for call in fetch.await_args_list
    }
    assert focused_queries == {"GPT-4o", "LLaVA-Onevision"}
    forwarded = fetch.await_args.args[0]
    assert "https://arxiv.org/html/2406.04264" in forwarded


def test_pdf_extract_keeps_positioned_table_before_long_html():
    import asyncio
    from unittest.mock import AsyncMock, patch

    from src.agent_tools.web_tools import PdfExtractTool, WebFetchTool

    positioned = (
        "[Positioned PDF table evidence, page 3.]\n"
        "Model | Metric-A | Metric-B\nTarget-7B | 81.2 | 94.6"
    )
    html = {"output": "prose " * 20_000, "exit_code": 0}
    with (
        patch.object(PdfExtractTool, "_positioned_table_evidence", return_value=positioned),
        patch.object(WebFetchTool, "execute", new=AsyncMock(return_value=html)),
    ):
        result = asyncio.run(PdfExtractTool().execute(
            '{"url":"https://arxiv.org/pdf/2406.04264",'
            '"query":"Target-7B Metric-A Metric-B"}',
            {},
        ))

    output = result["output"]
    assert "Target-7B | 81.2 | 94.6" in output
    assert output.index("Positioned PDF table evidence") < output.index("Focused HTML evidence")


def test_pdf_table_region_prefers_exact_requested_rows_over_named_variants():
    from src.agent_tools.web_tools import PdfExtractTool

    rows = [
        (10.0, [{"text": "Table"}, {"text": "4:"}, {"text": "Main"}]),
        (20.0, [{"text": "Model"}, {"text": "AIME"}, {"text": "MATH-500"}]),
        (30.0, [{"text": "DeepSeek-R1"}, {"text": "79.8"}, {"text": "97.3"}]),
        (40.0, [{"text": "OpenAI-o1"}, {"text": "74.3"}, {"text": "96.4"}]),
        (100.0, [{"text": "Table"}, {"text": "15:"}, {"text": "Distilled"}]),
        (110.0, [{"text": "Model"}, {"text": "AIME"}, {"text": "MATH-500"}]),
        (120.0, [{"text": "DeepSeek-R1-Distill-Qwen-7B"}, {"text": "55.5"}, {"text": "92.8"}]),
        (130.0, [{"text": "DeepSeek-R1-Distill-Qwen-32B"}, {"text": "72.6"}, {"text": "94.3"}]),
    ]

    selected = PdfExtractTool._select_positioned_table_region(
        rows,
        metric_terms=["AIME", "MATH-500"],
        model_terms=["DeepSeek-R1", "OpenAI-o1"],
        requested_table_number=None,
    )

    text = " ".join(word["text"] for _top, words in selected for word in words)
    assert "DeepSeek-R1 79.8 97.3" in text
    assert "Distill" not in text


def test_pdf_extract_positioned_target_prefers_model_present_in_rows():
    from src.agent_tools.web_tools import PdfExtractTool

    broad_query_models = [
        "GLM-4.6V",
        "Qwen3-VL-A22B-Instruct",
        "Seed-1.5-VL-Thinking",
    ]
    glm_rows = [
        (78.0, [
            {"text": "Task", "x0": 111},
            {"text": "Benchmark", "x0": 171},
            {"text": "GLM-4.6V", "x0": 302},
            {"text": "Qwen2.5-VL", "x0": 382},
        ]),
        (480.0, [
            {"text": "RefCOCO-avg", "x0": 171},
            {"text": "88.6", "x0": 302},
            {"text": "90.3", "x0": 382},
        ]),
    ]
    seed_rows = [
        (138.0, [
            {"text": "Capability", "x0": 76},
            {"text": "Benchmark", "x0": 136},
            {"text": "Seed", "x0": 219},
            {"text": "Qwen", "x0": 504},
        ]),
        (147.0, [
            {"text": "1.5-VL", "x0": 219},
            {"text": "2.5-VL", "x0": 504},
        ]),
        (159.0, [
            {"text": "thinking", "x0": 219},
            {"text": "non-thinking", "x0": 504},
        ]),
        (510.0, [
            {"text": "RefCOCO-avg", "x0": 136},
            {"text": "91.3", "x0": 219},
            {"text": "91.6", "x0": 504},
        ]),
    ]

    assert (
        PdfExtractTool._select_positioned_target_model(broad_query_models, glm_rows)
        == "GLM-4.6V"
    )
    assert (
        PdfExtractTool._select_positioned_target_model(broad_query_models, seed_rows)
        == "Seed-1.5-VL-Thinking"
    )


def test_pdf_extract_is_native_schema_and_rag_tool():
    from src.agent_tools import TOOL_HANDLERS
    from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

    names = {item["function"]["name"] for item in FUNCTION_TOOL_SCHEMAS}
    assert "pdf_extract" in names
    assert "pdf_extract" in TOOL_HANDLERS
    assert "pdf_extract" in BUILTIN_TOOL_DESCRIPTIONS


def test_positioned_pdf_keeps_continuous_rows_between_table_anchors():
    source = (Path(__file__).parents[1] / "src" / "agent_tools" / "web_tools.py").read_text()
    assert "table_top = max(0.0, min(anchors) - 100)" in source
    assert "table_bottom = max(anchors) + 100" in source
    assert "table_top <= row[0] <= table_bottom" in source


def test_pdf_table_model_match_survives_split_hyphenated_name():
    from src.agent_tools.web_tools import PdfExtractTool

    assert PdfExtractTool._pdf_row_contains_term(
        "LLaVA- Onevision [24] 2024-08 32 frm 83.5 56.4",
        "LLaVA-Onevision",
    )
    assert not PdfExtractTool._pdf_row_contains_term(
        "GPT-4o 83.7 68.8", "LLaVA-Onevision"
    )


def test_pdf_table_exact_model_match_rejects_named_variants():
    from src.agent_tools.web_tools import PdfExtractTool

    assert PdfExtractTool._pdf_row_exact_term_match(
        "DeepSeek-VL2 | 0.4B | 93.3 | 86.0 | 84.2",
        "DeepSeek-VL2",
    )
    assert PdfExtractTool._pdf_row_exact_term_match(
        "LLaVA- Onevision | 83.5 | 56.4",
        "LLaVA-Onevision",
    )
    assert not PdfExtractTool._pdf_row_exact_term_match(
        "DeepSeek-VL2-Tiny | 0.4B | 88.9 | 81.0 | 80.7",
        "DeepSeek-VL2",
    )
    assert not PdfExtractTool._pdf_row_exact_term_match(
        "DeepSeek-VL2-Small | 0.4B | 92.3 | 84.5 | 83.4",
        "DeepSeek-VL2",
    )


def test_pdf_model_alias_matches_abbreviated_header_not_named_variant():
    from src.agent_tools.web_tools import PdfExtractTool

    assert "R1-Zero" in PdfExtractTool._pdf_model_suffix_aliases(
        "DeepSeek-R1-Zero"
    )
    assert PdfExtractTool._pdf_row_contains_model_alias(
        "Benchmark | R1-Zero | R1-Dev1 | R1",
        "DeepSeek-R1-Zero",
    )
    assert not PdfExtractTool._pdf_row_contains_model_alias(
        "DeepSeek-R1-Distill-Qwen-32B | 72.6 | 94.3",
        "DeepSeek-R1",
    )


def test_pdf_metric_terms_include_short_table_acronyms_without_generic_noise():
    from src.agent_tools.web_tools import PdfExtractTool

    for term in ("TR", "AR", "NQA", "ER", "PQA", "AO", "AC"):
        assert PdfExtractTool._looks_like_pdf_metric_term(term)
    for term in ("PDF", "URL", "HTML", "GPT", "LLM", "VLM"):
        assert not PdfExtractTool._looks_like_pdf_metric_term(term)
    tokens = PdfExtractTool._pdf_query_tokens(
        "Table scores for TR AR NQA ER PQA AO AC"
    )
    assert {"TR", "AR", "NQA", "ER", "PQA", "AO", "AC"} <= set(tokens)


def test_pdf_model_terms_reject_hyphenated_query_prose():
    from src.agent_tools.web_tools import PdfExtractTool

    for term in ("GPT-4o", "LLaVA-Onevision", "DeepSeek-VL2", "Qwen3-235B-A22B"):
        assert PdfExtractTool._looks_like_pdf_model_term(term)
    for term in ("multiple-choice", "state-of-the-art", "cross-document"):
        assert not PdfExtractTool._looks_like_pdf_model_term(term)
    for term in ("1", "2024", "2501.12948"):
        assert not PdfExtractTool._looks_like_pdf_model_term(term)


def test_pdf_short_metric_matching_uses_cells_not_substrings():
    from src.agent_tools.web_tools import PdfExtractTool

    table_words = [{"text": "TR"}, {"text": "AR"}, {"text": "VS∗"}]
    prose_words = [{"text": "arXiv"}, {"text": "training"}, {"text": "report"}]
    assert PdfExtractTool._pdf_words_contain_metric(table_words, "TR")
    assert PdfExtractTool._pdf_words_contain_metric(table_words, "AR")
    assert not PdfExtractTool._pdf_words_contain_metric(prose_words, "TR")
    assert not PdfExtractTool._pdf_words_contain_metric(prose_words, "AR")


def test_pdf_table_label_matching_is_exact():
    from src.agent_tools.web_tools import PdfExtractTool

    rows = [
        (90.0, [{"text": "TR"}, {"text": "AR"}]),
        (459.0, [{"text": "Table"}, {"text": "2."}, {"text": "Results"}]),
    ]
    assert PdfExtractTool._pdf_rows_contain_table_label(rows, 2)
    assert not PdfExtractTool._pdf_rows_contain_table_label(rows, 3)


def test_plain_pdf_web_fetch_redirects_to_pdf_extract():
    import asyncio
    from src.agent_tools.web_tools import WebFetchTool

    result = asyncio.run(WebFetchTool().execute(
        '{"url":"https://arxiv.org/pdf/2502.13923"}', {}
    ))
    assert result["exit_code"] == 1
    assert "Use pdf_extract" in result["error"]


def test_pdf_web_fetch_auto_focuses_from_active_request():
    import asyncio
    from unittest.mock import patch
    from src.agent_tools.web_tools import WebFetchTool

    result_doc = {
        "content": "noise\nDocVQA 96.4 ChartQA 89.5 TextVQA 83.5\nnoise",
        "title": "paper",
    }
    ctx = {"client_runtime_context": {"request_text": (
        "Read the PDF and extract Qwen2.5-VL-72B DocVQA ChartQA TextVQA"
    )}}
    with patch("src.search.content.fetch_webpage_content", return_value=result_doc):
        result = asyncio.run(WebFetchTool().execute(
            '{"url":"https://arxiv.org/pdf/2502.13923"}', ctx
        ))
    assert result["exit_code"] == 0
    assert "DocVQA 96.4" in result["output"]


def test_python_http_download_is_rejected_before_subprocess():
    import asyncio
    from src.agent_tools.subprocess_tools import PythonTool

    result = asyncio.run(PythonTool().execute(
        'import requests; requests.get("https://example.test/file.pdf")', {}
    ))
    assert result["exit_code"] == 1
    assert "Use pdf_extract" in result["error"]
    subprocess_download = asyncio.run(PythonTool().execute(
        "import subprocess; subprocess.run(['curl', 'https://example.test/a.pdf'])", {}
    ))
    assert subprocess_download["exit_code"] == 1
    assert "Use pdf_extract" in subprocess_download["error"]
    urlretrieve = asyncio.run(PythonTool().execute(
        'import urllib.request; urllib.request.urlretrieve("https://example.test/a.pdf", "/tmp/a.pdf")',
        {},
    ))
    assert urlretrieve["exit_code"] == 1


def test_python_surfaces_failed_child_viewer_even_when_script_exits_zero():
    import asyncio
    from src.agent_tools.subprocess_tools import PythonTool

    result = asyncio.run(PythonTool().execute(
        "import sys; print(\"xdg-open: no method available for opening '/tmp/a.png'\", file=sys.stderr)",
        {},
    ))

    assert result["exit_code"] == 1
    assert "child operation failed" in result["error"]


def test_python_keeps_warning_only_stderr_successful():
    import asyncio
    from src.agent_tools.subprocess_tools import PythonTool

    result = asyncio.run(PythonTool().execute(
        "import sys; print('ordinary warning', file=sys.stderr)",
        {},
    ))

    assert result["exit_code"] == 0


def test_python_emits_one_final_bare_expression_without_duplicating_print():
    import asyncio
    from src.agent_tools.subprocess_tools import PythonTool

    bare = asyncio.run(PythonTool().execute(
        "from collections import Counter\nCounter([1, 1, 2])", {},
    ))
    explicit = asyncio.run(PythonTool().execute("print('once')", {}))

    assert bare["exit_code"] == 0
    assert bare["output"] == "Counter({1: 2, 2: 1})"
    assert explicit["output"] == "once"


def test_python_loaded_code_sees_virtual_workspace_alias(monkeypatch, tmp_path):
    """Absolute /workspace paths must work inside generated Python scripts."""
    import asyncio
    import shutil
    import sys
    import venv
    from types import SimpleNamespace

    from src import containment
    if not containment._bwrap_available():
        pytest.skip("functional bubblewrap namespaces unavailable")

    from pathlib import Path

    from src.agent_tools import subprocess_tools
    from src import tool_execution
    workspace = tmp_path
    environment = tmp_path / "confined-venv"
    venv.EnvBuilder(with_pip=False).create(environment)
    monkeypatch.setattr(subprocess_tools, "sys", SimpleNamespace(
        prefix=str(environment),
        base_prefix=sys.base_prefix,
        executable=str(environment / "bin" / "python"),
        version_info=sys.version_info,
    ))
    script = workspace / ".python-workspace-alias-test.py"
    output = workspace / ".python-workspace-alias-test.txt"
    outside = workspace.parent / "host-sibling.txt"
    outside.write_text("must stay hidden from private /tmp")
    script.write_text(
        "from pathlib import Path; "
        "assert not list(Path('/tmp').rglob('host-sibling.txt')); "
        "Path('/workspace/.python-workspace-alias-test.txt').write_text('ok')"
    )
    monkeypatch.setattr(tool_execution, "agent_cwd", lambda: str(workspace))
    result = asyncio.run(subprocess_tools.PythonTool().execute(
        "import runpy; runpy.run_path('/workspace/.python-workspace-alias-test.py', run_name='__main__')",
        {},
    ))
    assert result["exit_code"] == 0, result
    assert output.read_text() == "ok"


def test_workspace_namespace_mounts_only_a_nested_python_environment(monkeypatch, tmp_path):
    import shlex

    from src.agent_tools import subprocess_tools

    monkeypatch.setattr(subprocess_tools.shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr(subprocess_tools.containment, "_bwrap_available", lambda: True)
    environment = tmp_path / "nested" / "venv"
    environment.mkdir(parents=True)
    (environment / "pyvenv.cfg").write_text("home = /usr/bin\n")
    command = subprocess_tools._wrap_workspace_namespace(
        "echo ok", str(tmp_path), interpreter_prefix=str(environment),
    )
    args = shlex.split(command)
    assert ["--ro-bind", str(environment), str(environment)] in [
        args[index:index + 3] for index in range(len(args) - 2)
    ]
    assert ["--tmpfs", "/tmp"] in [
        args[index:index + 2] for index in range(len(args) - 1)
    ]


def test_workspace_namespace_rejects_broad_or_symlinked_python_prefixes(monkeypatch, tmp_path):
    import shlex

    from src.agent_tools import subprocess_tools

    monkeypatch.setattr(subprocess_tools.shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr(subprocess_tools.containment, "_bwrap_available", lambda: True)
    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to("/", target_is_directory=True)
    # Compared against the argv with no interpreter prefix at all: an unsafe
    # prefix must add *nothing*. Asserting the absence of a literal
    # `--ro-bind <prefix> <prefix>` instead would also fire on a base mount the
    # argv makes for its own reasons -- /home and /mnt are read-only binds
    # there -- which says nothing about whether the prefix was rejected.
    baseline = shlex.split(
        subprocess_tools._wrap_workspace_namespace("echo ok", str(tmp_path))
    )
    for unsafe_prefix in ("/", "/tmp", "/var", "/home", str(linked_root)):
        command = subprocess_tools._wrap_workspace_namespace(
            "echo ok", str(tmp_path), interpreter_prefix=unsafe_prefix,
        )
        args = shlex.split(command)
        assert args == baseline, f"prefix {unsafe_prefix} changed the namespace argv"
        assert ["--tmpfs", "/tmp"] in [
            args[index:index + 2] for index in range(len(args) - 1)
        ]
        assert ["--bind", str(tmp_path), "/workspace"] in [
            args[index:index + 3] for index in range(len(args) - 2)
        ]


def test_workspace_namespace_preserves_the_64_bit_dynamic_loader(monkeypatch):
    """The namespace's /lib64 must mirror usrmerge hosts, not /usr/lib."""
    import shlex

    from src.agent_tools import subprocess_tools

    monkeypatch.setattr(subprocess_tools.shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr(subprocess_tools.containment, "_bwrap_available", lambda: True)
    command = subprocess_tools._wrap_workspace_namespace("echo ok", "/tmp/workspace")
    assert command is not None
    args = shlex.split(command)
    assert ["--symlink", "usr/lib64", "/lib64"] == args[args.index("/lib") + 1 : args.index("/lib") + 4]


def test_bash_rejects_http_download_and_sudo_before_subprocess():
    import asyncio
    from src.agent_tools.subprocess_tools import BashTool

    download = asyncio.run(BashTool().execute(
        'curl -L https://example.test/paper.pdf -o /tmp/paper.pdf', {}
    ))
    assert download["exit_code"] == 1
    assert "Use pdf_extract" in download["error"]
    privileged = asyncio.run(BashTool().execute("sudo apt-get install poppler-utils", {}))
    assert privileged["exit_code"] == 1
    assert "privilege escalation" in privileged["error"]


