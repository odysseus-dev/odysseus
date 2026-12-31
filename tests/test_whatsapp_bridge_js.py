"""Run the Node tests of the WhatsApp bridge session and window."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
@pytest.mark.parametrize("name", ["whatsappBridgeSession.test.mjs", "whatsappWindow.test.mjs"])
def test_node(name):
    result = subprocess.run([shutil.which("node"), "--test", f"tests/{name}"],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)

    assert result.returncode == 0, result.stdout + result.stderr
