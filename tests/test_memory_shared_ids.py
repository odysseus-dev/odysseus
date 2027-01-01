"""Memories that share an id can be separated by their owner, and no change reaches the wrong one."""
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import routes.memory_routes as memory_routes
from src.memory import MemoryManager, SharedMemoryId, drop_memory, only_memory


class _Index:
    """One text for each id, as the real index holds them."""
    healthy = True

    def __init__(self, texts):
        self.texts = dict(texts)

    def add(self, memory_id, text):
        self.texts[memory_id] = text

    def remove(self, memory_id):
        self.texts.pop(memory_id, None)

    def add_many(self, rows):
        for row in rows:
            self.add(row["id"], row["text"])


def _row(memory_id, text, owner="alice", **fields):
    return {"id": memory_id, "text": text, "owner": owner, "category": "fact", "source": "user",
            "timestamp": 1_700_000_000, "uses": 0, **fields}


@pytest.fixture
def api(tmp_path, monkeypatch):
    def start(*rows, user="alice", index=()):
        manager, vector = MemoryManager(str(tmp_path)), _Index(index)
        manager.save(list(rows))
        monkeypatch.setattr(memory_routes, "get_current_user", lambda request: state.user)
        router = memory_routes.setup_memory_routes(manager, SimpleNamespace(), memory_vector=vector)
        table = {(route.path_format, method): route.endpoint for route in router.routes for method in route.methods}

        def call(method, path, *args, **kwargs):
            return table["/api/memory/{memory_id}" + path, method](None, *args, **kwargs)

        state = SimpleNamespace(
            user=user, manager=manager, vector=vector, call=call,
            stored=lambda: json.loads((tmp_path / "memory.json").read_text()))
        return state
    return start


CHANGES = [
    ("PUT", "", dict(text="changed", category="fact")),
    ("POST", "/pin", dict(pinned=True)),
    ("DELETE", "", {}),
]


@pytest.mark.parametrize("method,path,arguments", CHANGES)
def test_an_ambiguous_change_is_refused_and_leaves_the_store_alone(api, method, path, arguments):
    app = api(_row("m", "tea"), _row("m", "coffee"))
    before = app.stored()
    with pytest.raises(HTTPException) as refused:
        app.call(method, path, "m", **arguments)
    assert refused.value.status_code == 409 and "Separate" in refused.value.detail
    assert app.stored() == before


def test_the_owner_separates_them_and_can_change_each(api):
    app = api(_row("m", "tea", pinned=True, history=[{"text": "water"}]), _row("m", "coffee"), _row("other", "x"),
              index={"other": "x"})
    result = app.call("POST", "/separate", "m")
    first, second, other = app.stored()
    assert result == {"ok": True, "separated": 1, "ids": ["m", second["id"]]}
    assert first == _row("m", "tea", pinned=True, history=[{"text": "water"}]) and other == _row("other", "x")
    assert second["id"] not in ("m", "other") and second == _row(second["id"], "coffee")
    assert app.vector.texts == {"m": "tea", second["id"]: "coffee", "other": "x"}

    after = app.stored()
    assert app.call("POST", "/separate", "m") == {"ok": True, "separated": 0, "ids": ["m"]}
    assert app.stored() == after

    app.call("DELETE", "", second["id"])
    assert [row["text"] for row in app.stored()] == ["tea", "x"]
    assert app.vector.texts == {"m": "tea", "other": "x"}


def test_two_accounts_with_one_id_change_only_their_own_memory(api):
    app = api(_row("m", "alice's"), _row("m", "bob's", owner="bob"))
    app.call("POST", "/pin", "m", pinned=True)
    app.call("PUT", "", "m", text="alice's new", category="fact")
    mine, theirs = app.stored()
    assert mine["text"] == "alice's new" and mine["pinned"] and theirs == _row("m", "bob's", owner="bob")
    assert "m" not in app.vector.texts, "the shared index cannot hold two texts under one id"

    assert app.call("POST", "/separate", "m") == {"ok": True, "separated": 0, "ids": ["m"]}
    assert app.stored() == [mine, theirs]

    app.call("DELETE", "", "m")
    assert app.stored() == [theirs] and app.vector.texts == {"m": "bob's"}
    with pytest.raises(HTTPException) as missing:
        app.call("DELETE", "", "m")
    assert missing.value.status_code == 404 and app.stored() == [theirs]


@pytest.mark.parametrize("method,path,arguments", [*CHANGES, ("POST", "/separate", {})])
def test_another_account_learns_nothing_and_changes_nothing(api, method, path, arguments):
    app = api(_row("m", "tea"), _row("m", "coffee"), user="mallory")
    before = app.stored()
    with pytest.raises(HTTPException) as refused:
        app.call(method, path, "m", **arguments)
    assert refused.value.status_code == 404 and app.stored() == before


def test_a_failed_save_changes_neither_the_store_nor_the_index(api, monkeypatch):
    app = api(_row("m", "tea"), _row("m", "coffee"), index={"m": "tea"})
    before = app.stored()
    with monkeypatch.context() as failing:
        def full(*args, **kwargs):
            raise OSError("disk full")
        failing.setattr("src.memory.atomic_write_text", full)
        with pytest.raises((HTTPException, OSError)):
            app.call("POST", "/separate", "m")
    assert app.stored() == before and app.vector.texts == {"m": "tea"}
    assert app.call("POST", "/separate", "m")["separated"] == 1


def test_an_index_that_is_down_does_not_undo_the_separation(api):
    app = api(_row("m", "tea"), _row("m", "coffee"))

    def down(*args):
        raise OSError("offline")
    app.vector.add = app.vector.remove = down
    assert app.call("POST", "/separate", "m")["separated"] == 1
    assert len({row["id"] for row in app.stored()}) == 2


def test_identical_entries_are_told_apart_by_place():
    twins = [_row("a", "same"), _row("b", "x"), _row("a", "same")]
    with pytest.raises(SharedMemoryId):
        only_memory([twins[0], twins[2]])
    drop_memory(twins, twins[2])
    assert [row["id"] for row in twins] == ["a", "b"]
    assert only_memory([]) is None and only_memory([twins[1]]) is twins[1]


@pytest.mark.parametrize("action", ["edit\nm\nchanged", "delete\nm"])
async def test_the_agent_tool_refuses_an_ambiguous_change(api, monkeypatch, action):
    import src.ai_interaction as tools
    app = api(_row("m", "tea"), _row("m", "coffee"), _row("m", "bob's", owner="bob"))
    monkeypatch.setattr(tools, "_memory_manager", app.manager)
    monkeypatch.setattr(tools, "_memory_vector", app.vector)
    before = app.stored()
    result = await tools.do_manage_memory(action, owner="alice")
    assert "share this ID" in result["error"] and app.stored() == before
    assert "error" not in await tools.do_manage_memory(action, owner="bob")
    assert app.stored()[:2] == before[:2]


def test_separate_legacy_id_through_asgi(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes.codex_routes import _find_endpoint

    manager = MemoryManager(str(tmp_path))
    foreign = _row("a/b", "other", owner="bob")
    manager.save([_row("a/b", "tea"), _row("a/b", "coffee"), foreign])
    monkeypatch.setattr(memory_routes, "get_current_user", lambda request: "alice")
    app = FastAPI()
    router = memory_routes.setup_memory_routes(manager, SimpleNamespace())
    assert _find_endpoint(router, "DELETE", "/api/memory/{memory_id}") is not None
    app.include_router(router)
    with TestClient(app) as client:
        path = "/api/memory/a%2Fb"
        assert len(client.get("/api/memory/").json()["memory"]) == 2
        assert client.delete(path).status_code == 409
        response = client.post(path + "/separate")
        assert response.status_code == 200 and response.json()["separated"] == 1
        assert client.post(path + "/separate").json()["separated"] == 0
        assert client.post(path + "/pin", data={"pinned": "true"}).status_code == 200
        assert client.put(path, data={"text": "green tea"}).status_code == 200
        assert client.get(path).status_code == 200
        assert client.delete(path).status_code == 200
    assert manager.load(owner="bob") == [foreign]
    assert [entry["text"] for entry in manager.load(owner="alice")] == ["coffee"]


async def test_provider_delete_refuses_ambiguous_owner_id(tmp_path):
    from src.memory_provider import NativeMemoryProvider

    manager = MemoryManager(str(tmp_path))
    rows = [_row("m", "tea"), _row("m", "coffee"), _row("m", "other", owner="bob")]
    manager.save(rows)
    provider = NativeMemoryProvider(manager)
    assert not await provider.delete("m", owner="alice")
    assert manager.load_all() == rows
    assert await provider.delete("m", owner="bob")
    assert manager.load_all() == rows[:2]


def test_service_delete_requires_one_match(tmp_path):
    from services.memory.service import MemoryService

    service = MemoryService(str(tmp_path))
    rows = [_row("m", "tea"), _row("m", "coffee"), _row("n", "water")]
    service.manager.save(rows)
    assert not service.delete("m")
    assert not service.delete("missing")
    assert service.manager.load_all() == rows
    assert service.delete("n")
    assert service.manager.load_all() == rows[:2]


def test_repair_skips_empty_id_without_aborting_other_rows(tmp_path):
    from tests.test_memory_tidy import _Lane, _store

    class StrictLane(_Lane):
        def upsert(self, ids, embeddings, documents, metadatas=None):
            if any(not str(i or "").strip() for i in ids):
                raise ValueError("empty id")
            super().upsert(ids, embeddings, documents, metadatas)

    manager = MemoryManager(str(tmp_path))
    (tmp_path / "memory.json").write_text(json.dumps([
        {"id": "", "text": "bad row", "owner": "alice", "category": "fact"},
        {"id": "good-1", "text": "valid row", "owner": "alice", "category": "fact"},
    ]))
    lane = StrictLane({})
    assert _store(tmp_path, lane).repair(manager.load_all_for_update) == 1
    assert lane.documents == {"good-1": "valid row"}
