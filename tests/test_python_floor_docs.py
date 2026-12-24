"""Native install docs state the real Python floor and the Debian 12 workaround.

``requirements.txt`` needs ``soupsieve>=4.0.0``, which only ships for Python
3.11.5 and newer. Debian 12 (bookworm) ships Python 3.11.2, so a native
``pip install -r requirements*.txt`` fails inside pip with "No matching
distribution found for soupsieve>=4.0.0", before ``setup.py`` or ``app.py``
can print their own version message. The docs are the only place a native
user sees the floor before that error.
"""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

NATIVE_INSTALL_DOCS = ("CONTRIBUTING.md", "website/setup.md")


def _min_python_version() -> str:
    """Read ``MIN_PYTHON_VERSION`` from setup.py without executing it."""
    tree = ast.parse((ROOT / "setup.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "MIN_PYTHON_VERSION" for t in node.targets
        ):
            return ".".join(str(part) for part in ast.literal_eval(node.value))
    raise AssertionError("setup.py no longer defines MIN_PYTHON_VERSION")


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


@pytest.mark.parametrize("rel", NATIVE_INSTALL_DOCS)
def test_native_install_docs_state_the_patch_level_floor(rel):
    floor = _min_python_version()
    text = _read(rel)
    assert f"Python {floor}+" in text, f"{rel} should state the Python {floor}+ floor"
    stale = re.findall(r"Python 3\.11\+", text)
    assert not stale, f"{rel} still advertises a bare 'Python 3.11+' floor, which admits 3.11.0-3.11.4"


@pytest.mark.parametrize("rel", NATIVE_INSTALL_DOCS)
def test_native_install_docs_name_debian_12_and_a_working_interpreter(rel):
    text = _read(rel)
    assert "Debian 12" in text, f"{rel} should name Debian 12, whose system Python is below the floor"
    assert "soupsieve" in text, f"{rel} should quote the pip error Debian 12 users actually see"
    # The workaround must select an interpreter that is not the system 3.11.2:
    # ``uv venv --python 3.11`` can still pick the system interpreter.
    assert re.search(r"uv venv \S+ --python 3\.1[2-9]", text), (
        f"{rel} should show a uv-managed interpreter above 3.11 as the Debian 12 workaround"
    )
