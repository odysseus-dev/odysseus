"""Run the editor image-model capability suite (node:test, no DOM)."""
import subprocess
from pathlib import Path


def test_image_model_caps_suite():
    result = subprocess.run(
        ["node", "--test", "tests/imageModelCaps.test.mjs"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
