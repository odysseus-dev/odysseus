import asyncio

from routes.cookbook import latest_versions


def _newer(monkeypatch, latest, installed):
    asked = []

    async def fetch(name):
        asked.append(name)
        return latest.get(name)

    monkeypatch.setattr(latest_versions, "_fetch", fetch)
    monkeypatch.setattr(latest_versions, "_cache", {})
    return asyncio.run(latest_versions.newer_versions(installed)), asked


def test_only_packages_with_a_newer_release_are_reported(monkeypatch):
    latest = {"vllm": {"version": "0.36.0", "requires_python": ">=3.11"}, "mlx-lm": {"version": "0.9.0", "requires_python": ""}}
    newer, _ = _newer(monkeypatch, latest, {"vllm": "0.22.0+cu130", "mlx-lm": "0.32.2", "offline": "1.0"})
    assert newer == {"vllm": latest["vllm"]}


def test_unknown_versions_and_odd_names_are_not_looked_up(monkeypatch):
    newer, asked = _newer(monkeypatch, {"vllm": {"version": "2.0", "requires_python": ""}},
                          {"vllm": "not a version", "../x": "1.0", "none": ""})
    assert (newer, asked) == ({}, ["vllm"])


def test_version_is_read_from_the_environment_that_owns_the_command(tmp_path):
    from routes.cookbook.package_probe import command_version

    cli = tmp_path / "bin" / "vllm"
    cli.parent.mkdir()
    cli.touch()
    assert command_version(str(cli), "vllm") == command_version(None, "vllm") == ""
    (tmp_path / "lib/python3.12/site-packages/vllm-0.22.0.dist-info").mkdir(parents=True)
    assert command_version(str(cli), "vllm") == "0.22.0"


def test_command_is_looked_up_in_the_chosen_environment(tmp_path):
    from routes.shell_routes import _venv_command

    cli = tmp_path / "env" / "bin" / "vllm"
    cli.parent.mkdir(parents=True)
    cli.touch(mode=0o755)
    assert _venv_command(str(tmp_path / "env"), "vllm") == str(cli)
    assert _venv_command(f"{tmp_path}/env/bin/activate", "vllm") == str(cli)
    assert _venv_command(str(tmp_path), "vllm") is _venv_command(None, "vllm") is None
