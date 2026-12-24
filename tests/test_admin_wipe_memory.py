"""Wiping all memories also removes the copy that the search index keeps."""
import json
from types import SimpleNamespace

from starlette.requests import Request

import routes.admin_wipe.admin_wipe_routes as wipe_routes
from core.database import Base
from tests.helpers.sqlite_db import make_temp_sqlite


def test_wiping_memories_empties_file_table_and_index(monkeypatch, tmp_path):
    sessions, _engine, _file = make_temp_sqlite(Base.metadata)
    monkeypatch.setattr(wipe_routes, "SessionLocal", sessions)
    monkeypatch.setattr(wipe_routes, "require_admin", lambda request: None)
    monkeypatch.setattr(wipe_routes, "DATA_DIR", str(tmp_path))
    store = tmp_path / "memory.json"
    store.write_text(json.dumps([{"id": "m1", "text": "Likes otters"}]))
    index = ["Likes otters"]

    def rebuild(memories):
        index[:] = [entry["text"] for entry in memories]

    router = wipe_routes.setup_admin_wipe_routes(None, SimpleNamespace(rebuild=rebuild))
    wipe = next(r for r in router.routes if r.path == "/api/admin/wipe/{kind}").endpoint
    assert wipe(kind="memory", request=Request({"type": "http"}))["status"] == "deleted"

    assert json.loads(store.read_text()) == []
    assert index == []
