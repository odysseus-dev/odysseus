import os
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
DIAGNOSIS_JS = ROOT / "static" / "js" / "cookbook-diagnosis.js"


def test_repair_kernels_pip_spec_is_shell_quoted():
    source = DIAGNOSIS_JS.read_text(encoding="utf-8")

    assert '"kernels<0.15"' in source
    assert " --break-system-packages kernels<0.15" not in source


def test_sglang_native_dependency_diagnosis_is_exposed_to_browser():
    source = DIAGNOSIS_JS.read_text(encoding="utf-8")

    assert r"Python\.h" in source
    assert r"libnuma\.so\.1" in source
    assert "SGLang native kernel/runtime" in source
    assert "libnuma-dev python3.12-dev build-essential" in source
    assert "sglang-kernel" in source


def test_missing_command_in_tmux_script_path():
    playwright_api = pytest.importorskip("playwright.sync_api")
    with playwright_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        )
        page = browser.new_page()
        page.goto(os.environ["ODYSSEUS_TEST_STATIC_ORIGIN"] + "/static/js/cookbook.js")
        messages = page.evaluate(
            """async logs => {
                const { _diagnose } = await import('/static/js/cookbook-diagnosis.js');
                return logs.map(log => _diagnose(log)?.message);
            }""",
            [
                "odysseus-tmux/serve_run.sh: line 25: llama-server: command not found",
                "odysseus-tmux/serve_run.sh: line 25: other: command not found",
                "tmux: command not found",
                "tmux not found",
                "No module named llama_cpp",
                "cmake: command not found\nllama-server: command not found",
                "zsh: command not found: tmux",
            ],
        )
        browser.close()

    native, unknown, shell, launcher, python_module, build, zsh = messages
    assert "llama-server" in native
    assert unknown is None
    assert "tmux is missing" in shell
    assert launcher == zsh == shell
    assert "llama-cpp-python" in python_module
    assert "cmake" in build
