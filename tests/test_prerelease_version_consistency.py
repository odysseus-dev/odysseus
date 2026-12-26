"""Verify consistent prerelease identity across runtime endpoints, UI formatter, and CI workflow."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_app_version_is_valid_semver_prerelease_and_harness_version_intact():
    from core.constants import APP_BUILD_VERSION, APP_VERSION

    assert APP_VERSION == "1.0.4-dev.s1"
    assert re.fullmatch(r"\d+\.\d+\.\d+-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*", APP_VERSION)
    assert re.fullmatch(r"\d+\.\d+\.\d+", APP_BUILD_VERSION)


def test_readiness_and_user_agent_report_consistent_prerelease_version():
    from core.constants import APP_VERSION
    from services.search import core as search_core
    from src.readiness import check_readiness

    assert APP_VERSION in search_core._scholarly_user_agent()
    payload = check_readiness()
    assert payload["version"] == APP_VERSION


def test_docker_publish_workflow_prerelease_pin_and_main_isolation():
    wf = (ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(encoding="utf-8")

    # Stable tags remain strictly gated on refs/heads/main.
    assert "value=latest,enable=${{ github.ref == 'refs/heads/main' }}" in wf
    assert "value=${{ steps.ver.outputs.version }},enable=${{ github.ref == 'refs/heads/main' }}" in wf
    assert "value=${{ steps.ver.outputs.version }}-${{ steps.ver.outputs.short }},enable=${{ github.ref == 'refs/heads/main' }}" in wf
    # Dev push uses prerelease-aware dev_pin to prevent double "-dev" suffixes.
    assert "value=${{ steps.ver.outputs.dev_pin }},enable=${{ github.ref == 'refs/heads/dev' }}" in wf
    assert "ODYSSEUS_SOURCE_COMMIT=${{ github.sha }}" in wf

    # Execute the exact shell tag-derivation rule for both prerelease and release APP_VERSION values.
    script = """
    for v in "1.0.4-dev.s1" "1.0.3"; do
      short="abcdef1"
      if [[ "$v" == *-* ]]; then
        dev_pin="${v}.${short}"
      else
        dev_pin="${v}-dev.${short}"
      fi
      echo "$v => $dev_pin"
    done
    """
    out = subprocess.check_output(["bash", "-c", script], text=True).strip().splitlines()
    assert out == [
        "1.0.4-dev.s1 => 1.0.4-dev.s1.abcdef1",
        "1.0.3 => 1.0.3-dev.abcdef1",
    ]


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
def test_settings_sidebar_formats_prerelease_version_cleanly():
    from core.constants import APP_BUILD_VERSION, APP_VERSION

    payload = {
        "version": APP_VERSION,
        "build": APP_BUILD_VERSION,
        "source_commit": "abcdef1234567890abcdef1234567890abcdef12",
    }
    source = (
        "import { formatSettingsBuildInfo } from './static/js/settings/sidebar.js';\n"
        f"console.log(JSON.stringify(formatSettingsBuildInfo({json.dumps(payload)})));\n"
    )
    res = subprocess.run(
        ["node", "--input-type=module", "-e", source],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    info = json.loads(res.stdout)
    assert info["versionLabel"] == f"v{APP_VERSION} \u00b7 build {APP_BUILD_VERSION}"
    assert info["commitLabel"] == "abcdef12"
