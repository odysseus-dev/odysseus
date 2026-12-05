"""Regression coverage for FastAPI and OpenTelemetry compatibility."""

from pathlib import Path


REQUIREMENTS = Path(__file__).resolve().parents[1] / "requirements.txt"


def test_requirements_exclude_broken_opentelemetry_api_1_46_0():
    requirements = [
        line.split("#", 1)[0].strip().replace(" ", "")
        for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
    ]

    assert "opentelemetry-api!=1.46.0" in requirements
