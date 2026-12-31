"""The launch command as the page shows it still starts the same server."""
import json
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from routes.cookbook_helpers import _validate_serve_cmd

ROOT = Path(__file__).resolve().parents[1]
MODEL = "/m/my model.gguf"
PLAIN = f"llama-server --model '{MODEL}' --host 0.0.0.0 --port 8000 -ngl 0 -c 40960"
COMMANDS = [
    PLAIN,
    f"""llama-server --model "$(printf %s '{MODEL}')" --host 0.0.0.0 --port 8000 -ngl 0""",
    "CUDA_VISIBLE_DEVICES=0,1 vllm serve org/model --port 8000 --max-model-len 8192 --trust-remote-code",
    "python3 -m sglang.launch_server --model-path org/model --port 30000 --tp 2",
    "ollama serve",
]
SCRIPT = """
import { formatServeCommand, serveCommandToRun } from './frontend/src/features/cookbook/domain/serve/commandText.js';
const commands = JSON.parse(process.argv[1]);
console.log(JSON.stringify(commands.map(command => {
  const shown = formatServeCommand(command);
  const again = formatServeCommand(serveCommandToRun(shown));
  return { shown, run: serveCommandToRun(shown), again: serveCommandToRun(again), direct: serveCommandToRun(command) };
})));
"""


def through_page(commands):
    result = subprocess.run(["node", "--input-type=module", "--eval", SCRIPT, json.dumps(commands)],
                            cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_editing_the_shown_command_keeps_its_words():
    for command, page in zip(COMMANDS, through_page(COMMANDS), strict=True):
        assert shlex.split(page["run"]) == shlex.split(command)
        assert page["again"] == page["run"]
    shown = through_page([PLAIN])[0]["shown"]
    assert shown.count("\n") >= 3


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary not on PATH")
def test_a_command_saved_with_stray_backslashes_works_again():
    """Earlier versions saved the shown command with its line breaks lost (#5979)."""
    broken = PLAIN.replace(" --", " \\ --")
    assert "\\ --model" in broken
    page = through_page([broken])[0]
    assert shlex.split(page["direct"]) == shlex.split(PLAIN)
    assert shlex.split(page["run"]) == shlex.split(PLAIN)


@pytest.mark.parametrize("separator", [" \\\n  ", " \\\r\n", " \\ ", "  \\  \\ "])
def test_the_server_accepts_wrapped_commands(separator):
    assert shlex.split(_validate_serve_cmd(PLAIN.replace(" --", f"{separator}--"))) == shlex.split(PLAIN)


def test_a_backslash_inside_a_word_is_kept():
    assert shlex.split(_validate_serve_cmd("llama-server --model /m/my\\ model.gguf --port 1"))[2] == MODEL
