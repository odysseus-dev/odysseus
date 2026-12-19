"""Backup import must dedup memories against the importing user only.

import_data deduped incoming memories against memory_manager.load_all()
(every tenant\'s rows), so a memory whose text matched ANY other user\'s
memory was silently skipped - the importing user lost their own data. The
dedup must be scoped to the caller\'s own memories. The full multi-tenant
store is still saved back.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import routes.backup_routes as br


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def _setup(monkeypatch, store, user="alice"):
    monkeypatch.setattr(br, "require_admin", lambda request: None)
    monkeypatch.setattr(br, "get_current_user", lambda request: user)

    mem = MagicMock()
    mem.load_all.return_value = list(store)
    # import_data reads through the strict loader so a store it cannot read is
    # never overwritten (#5673); the double has to offer the same entry point.
    mem.load_all_for_update.return_value = list(store)
    saved = {}
    mem.save.side_effect = lambda entries: saved.__setitem__("entries", entries)

    skills = MagicMock()
    skills.load_all.return_value = []
    router = br.setup_backup_routes(mem, MagicMock(), skills)
    endpoint = None
    for r in router.routes:
        if r.path == "/api/import" and "POST" in getattr(r, "methods", set()):
            endpoint = r.endpoint
    assert endpoint is not None
    return endpoint, saved


def test_user_can_import_memory_matching_another_users_text(monkeypatch):
    # bob already has "buy milk"; alice imports her own "Buy Milk".
    endpoint, saved = _setup(monkeypatch, [{"text": "buy milk", "owner": "bob"}])
    body = {"memories": [{"text": "Buy Milk"}]}
    asyncio.run(endpoint(_Req(body)))
    texts_by_owner = {(e.get("owner"), e.get("text")) for e in saved["entries"]}
    assert ("alice", "Buy Milk") in texts_by_owner  # not dropped as a "duplicate"
    assert ("bob", "buy milk") in texts_by_owner     # other tenant preserved


def test_users_own_duplicate_is_still_skipped(monkeypatch):
    endpoint, saved = _setup(monkeypatch, [{"text": "buy milk", "owner": "alice"}])
    body = {"memories": [{"text": "Buy Milk"}]}
    asyncio.run(endpoint(_Req(body)))
    alice_milk = [e for e in saved["entries"]
                  if e.get("owner") == "alice" and e.get("text", "").lower() == "buy milk"]
    assert len(alice_milk) == 1  # the real duplicate is still deduped


def test_restored_memory_gets_new_id_when_its_id_is_already_live(monkeypatch):
    # The user edited "Paris" to "Berlin" after exporting, so the backup row
    # carries the live id with old text. Reusing that id made a later delete
    # of the stale row remove the current memory too.
    endpoint, saved = _setup(
        monkeypatch, [{"id": "m1", "text": "I live in Berlin", "owner": "alice"}]
    )
    body = {"memories": [
        {"id": "m1", "text": "I live in Paris", "owner": "alice"},
        {"id": "m2", "text": "likes tea", "owner": "alice"},
    ]}
    asyncio.run(endpoint(_Req(body)))
    ids = [e["id"] for e in saved["entries"]]
    assert len(ids) == len(set(ids)) == 3
    by_text = {e["text"]: e["id"] for e in saved["entries"]}
    assert by_text["I live in Berlin"] == "m1"  # live row keeps its id
    assert by_text["I live in Paris"] != "m1"
    assert by_text["likes tea"] == "m2"  # non-colliding ids are kept
