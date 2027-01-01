"""Execute terminal stream-error classification under Node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


_REPO = Path(__file__).resolve().parents[1]
_MODULE = (_REPO / "static" / "js" / "chatStreamErrors.js").as_uri()


def test_terminal_provider_errors_preserve_text_and_never_auto_retry():
    if not shutil.which("node"):
        pytest.skip("node is not installed")

    script = f"""
      import {{ createTerminalStreamError, isRecoverableStreamError }} from {json.dumps(_MODULE)};
      const stringError = createTerminalStreamError({{ status: 401, error: 'invalid key' }});
      const objectError = createTerminalStreamError({{ status: 404, error: {{ message: 'model missing' }} }});
      console.log(JSON.stringify({{
        stringMessage: stringError.message,
        objectMessage: objectError.message,
        terminalRecoverable: isRecoverableStreamError(stringError),
        eofRecoverable: isRecoverableStreamError(new Error('Stream closed before completion')),
        networkRecoverable: isRecoverableStreamError(new TypeError('fetch failed')),
      }}));
    """
    result = subprocess.run(
        ["node", "--input-type=module"],
        input=script,
        capture_output=True,
        text=True,
        cwd=_REPO,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "stringMessage": "invalid key",
        "objectMessage": "model missing",
        "terminalRecoverable": False,
        "eofRecoverable": True,
        "networkRecoverable": True,
    }


def _evaluate(expression):
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    script = f"""
      import {{ httpErrorText, reportsMissingToolSupport }} from {json.dumps(_MODULE)};
      console.log(JSON.stringify({expression}));
    """
    result = subprocess.run(
        ["node", "--input-type=module"], input=script, capture_output=True, text=True, cwd=_REPO, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_only_a_missing_tool_capability_counts_as_one():
    genuine = [
        "registry.ollama.ai/library/gemma:2b does not support tools",
        "This model doesn't support tool use",
        "No endpoints found that support tool use. Try disabling \"browser\".",
        "\"auto\" tool choice requires --enable-auto-tool-choice and --tool-call-parser to be set",
        "Tool calling is not supported for this model",
    ]
    unrelated = [
        "A background tool job is still running in this chat",
        "Service restarting, it will resume automatically",
        "MCP tool search_files timed out",
        "Invalid tool approval decision.",
        "The tool server does not support this file type",
        "",
        None,
    ]
    verdicts = _evaluate(f"{json.dumps(genuine + unrelated)}.map(m => reportsMissingToolSupport(m))")

    assert verdicts == [True] * len(genuine) + [False] * len(unrelated)


@pytest.mark.parametrize("body, expected", [
    ('{"detail": "Disk is full"}', "Disk is full"),
    ('{"detail": [{"loc": ["body", "message"], "msg": "Field required"}]}', "Field required"),
    ('{"detail": {"message": "Session is busy"}}', "Session is busy"),
    ('{"error": {"message": "say \\"hi\\" first"}}', 'say "hi" first'),
    ('{"message": "Rate limited"}', "Rate limited"),
    ("Bad gateway", "Bad gateway"),
    ("<html>" + "x" * 300, "Error 502"),
    ("{}", "Error 502"),
    ("", "Error 502"),
])
def test_http_errors_show_their_text(body, expected):
    assert _evaluate(f"httpErrorText(502, {json.dumps(body)})") == expected
