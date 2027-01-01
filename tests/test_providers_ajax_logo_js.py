"""Every Ajax version shows the Ajax mark, and no other model does."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not on PATH")


def test_only_ajax_models_get_the_ajax_mark():
    ajax = ["Ajax", "Ajax-9B-GGUF", "Ajax-9B-MLX-8bit", "pewdsiepie/Ajax-9B-GPTQ-Int4", "ajax-router"]
    other = ["qwen3-8b", "llama-3-8b", "gpt-oss-20b"]
    script = (
        f"import {{ providerLogo }} from {json.dumps((_REPO / 'static/js/providers.js').as_uri())};"
        f"console.log(JSON.stringify([{json.dumps(ajax)}, {json.dumps(other)}].map(names => names.map(providerLogo))));"
    )
    done = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    marks, others = json.loads(done.stdout)
    assert len(set(marks)) == 1 and marks[0]
    assert marks[0] not in others
