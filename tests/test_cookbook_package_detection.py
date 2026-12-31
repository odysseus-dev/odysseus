"""The packages that Cookbook lists. Their detection: test_cookbook_package_status.py."""

from pathlib import Path


def test_transformers_is_listed_as_image_dependency():
    src = (Path(__file__).resolve().parents[1] / "routes" / "shell_routes.py").read_text(encoding="utf-8")

    assert '"name": "transformers"' in src
    assert '"pip": "transformers"' in src
    assert '"transformers",' in src
