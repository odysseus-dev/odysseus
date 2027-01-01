"""The command line tool works on a store with a damaged row, and never on one it cannot read."""
import json
from types import SimpleNamespace

import pytest

from src.memory import MemoryManager
from tests.helpers.cli_loader import load_script

ROWS = [{"id": "m1", "text": "existing"}, "corrupt-row", None]


@pytest.fixture
def cli(monkeypatch, tmp_path):
    module = load_script("odysseus-memory")
    module._mgr = MemoryManager(str(tmp_path))
    module.emitted = []
    monkeypatch.setattr(module, "emit", lambda value, args: module.emitted.append(value))
    return module


def _store(tmp_path, content):
    path = tmp_path / "memory.json"
    path.write_text(content, encoding="utf-8")
    return path


def test_add_and_delete_tolerate_a_damaged_row(cli, tmp_path):
    path = _store(tmp_path, json.dumps(ROWS))

    cli.cmd_add(SimpleNamespace(text="new", category="fact", owner=None))
    cli.cmd_delete(SimpleNamespace(id="m1"))

    assert cli.emitted[0]["text"] == "new"
    assert cli.emitted[1]["deleted"]["id"] == "m1"
    texts = [row["text"] for row in json.loads(path.read_text(encoding="utf-8")) if isinstance(row, dict)]
    assert texts == ["new"]


@pytest.mark.parametrize("command,args", [
    ("cmd_add", {"text": "new", "category": "fact", "owner": None}),
    ("cmd_delete", {"id": "m1"}),
])
def test_an_unreadable_store_is_left_alone(cli, tmp_path, command, args):
    path = _store(tmp_path, '[{"id": "m1", "text": "cut off')

    with pytest.raises(SystemExit):
        getattr(cli, command)(SimpleNamespace(**args))

    assert path.read_text(encoding="utf-8") == '[{"id": "m1", "text": "cut off'
