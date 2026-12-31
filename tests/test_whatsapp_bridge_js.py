"""Run the Node tests of the WhatsApp bridge session."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
def test_bridge_session():
    result = subprocess.run([shutil.which("node"), "--test", "tests/whatsappBridgeSession.test.mjs"],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)

    assert result.returncode == 0, result.stdout + result.stderr
