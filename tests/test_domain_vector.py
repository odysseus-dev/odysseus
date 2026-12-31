"""Tests for the Chroma-backed domain alias index and top-result lookup."""

from types import SimpleNamespace
import asyncio

from routes.search import search_routes
from services.search import url_guard
from src.domain_vector import DomainVectorStore, _seed_rows


class _FakeCollection:
    def __init__(self, query_result=None):
        self.query_result = query_result or {"ids": [[]], "distances": [[]], "documents": [[]], "metadatas": [[]]}
        self.upserts = []
        self.existing = {"ids": [], "documents": [], "metadatas": []}

    def count(self):
        existing = len(self.existing["ids"])
        if existing:
            return existing
        return len((self.query_result.get("ids") or [[]])[0])

    def get(self, ids=None, include=None, where=None):
        if where:
            return {"ids": [], "documents": [], "metadatas": []}
        return self.existing

    def query(self, **kwargs):
        return self.query_result

    def upsert(self, **kwargs):
        self.upserts.append(kwargs)

    def delete(self, ids=None, where=None):
        return None


class _FakeLane:
    name = "fastembed"

    def __init__(self, collection):
        self.collection = collection

    def count(self):
        return self.collection.count()

    def encode(self, texts):
        return [[0.0] for _ in texts]

    def stats(self):
        return {"name": self.name}


class _FakeStore:
    def __init__(self, match=None):
        self.match = match
        self.remembered = []
        self.lookups = []

    def lookup(self, query, owner=None):
        self.lookups.append((query, owner))
        return self.match

    def remember(self, query, url, title="", owner=None):
        self.remembered.append((query, url, title, owner))
        return True


class _FakeRequest:
    def __init__(self, payload, user=None):
        self._payload = payload
        self.query_params = {}
        self.headers = {"content-type": "application/json"}
        self.state = SimpleNamespace(current_user=user, api_token=False)

    async def json(self):
        return self._payload


def _store_with_lanes(*lanes):
    store = object.__new__(DomainVectorStore)
    store._model = None
    store._healthy = True
    store._lanes = list(lanes)
    store._collection = lanes[0].collection if lanes else None
    return store


def _endpoint(store):
    router = search_routes.setup_search_routes(None, domain_store=store)
    return next(route for route in router.routes if getattr(route, "path", "") == "/api/search/top")


def test_seed_rows_are_stable_and_cover_common_sites():
    rows = _seed_rows()
    by_id = {row["id"]: row for row in rows}

    assert len(by_id) == len(rows)
    assert all(row["metadata"]["source"] == "seed" for row in rows)
    assert all(row["metadata"]["url"].startswith(("http://", "https://")) for row in rows)
    assert "seed:google_maps:" in "\n".join(by_id)
    gmail = [row for row in rows if row["metadata"]["name"] == "Gmail"]
    assert gmail and gmail[0]["metadata"]["query"] == "Gmail"


def test_domain_lookup_filters_low_scores_and_dedupes_urls():
    collection = _FakeCollection({
        "ids": [["a", "b", "c"]],
        "distances": [[0.1, 0.2, 0.9]],
        "documents": [["Google Maps — maps", "Google Maps — google maps", "Unrelated"]],
        "metadatas": [[
            {"name": "Google Maps", "url": "https://www.google.com/maps", "query": "Google Maps", "source": "seed"},
            {"name": "Google Maps", "url": "https://www.google.com/maps", "query": "Google Maps", "source": "seed"},
            {"name": "Unrelated", "url": "https://example.com/", "query": "Unrelated", "source": "seed"},
        ]],
    })
    store = _store_with_lanes(_FakeLane(collection))

    match = store.lookup("google maps")

    assert match["id"] == "a"
    assert match["score"] == 0.9
    assert match["url"] == "https://www.google.com/maps"
    assert len(store.search("google maps", k=5)) == 2


def test_domain_remember_upserts_a_learned_alias(monkeypatch):
    monkeypatch.setattr(url_guard, "check_outbound_url", lambda url, **kwargs: (True, "ok"))
    collection = _FakeCollection()
    store = _store_with_lanes(_FakeLane(collection))

    assert store.remember("  Google Maps  ", "https://www.google.com/maps", "Google Maps", owner="alice") is True

    row = collection.upserts[0]
    assert row["ids"][0].startswith("learn:")
    assert row["documents"][0] == "Google Maps — Google Maps"
    assert row["metadatas"][0]["source"] == "learned"
    assert row["metadatas"][0]["owner"] == "alice"
    assert row["metadatas"][0]["query"] == "Google Maps"

    # Anonymous requests must not write learned entries.
    assert store.remember("Google Maps", "https://www.google.com/maps", "Google Maps", owner=None) is False
    assert store.remember("Google Maps", "https://www.google.com/maps", "Google Maps", owner="   ") is False


def test_domain_lookup_isolates_learned_entries_by_owner_and_prefers_seed():
    collection = _FakeCollection({
        "ids": [["learn:alice", "learn:unowned", "seed:portal"]],
        "distances": [[0.1, 0.05, 0.1]],
        "documents": [["Alice Portal — portal", "Legacy — portal", "Seed Portal — portal"]],
        "metadatas": [[
            {"name": "Alice Portal", "url": "https://alice.example.com/", "query": "alice secret", "source": "learned", "owner": "alice"},
            {"name": "Legacy", "url": "https://legacy.example.com/", "query": "legacy", "source": "learned"},
            {"name": "Seed Portal", "url": "https://seed.example.com/", "query": "Seed Portal", "source": "seed"},
        ]],
    })
    store = _store_with_lanes(_FakeLane(collection))

    # User B cannot see User A's learned entry or legacy unowned learned entries.
    bob_rows = store.search("portal", k=5, owner="bob")
    assert [r["id"] for r in bob_rows] == ["seed:portal"]

    # Anonymous callers only see seed rows.
    anon_rows = store.search("portal", k=5, owner=None)
    assert [r["id"] for r in anon_rows] == ["seed:portal"]

    # User A sees seed first on equal score, plus their own learned entry (never unowned).
    alice_rows = store.search("portal", k=5, owner="alice")
    assert [r["id"] for r in alice_rows] == ["seed:portal", "learn:alice"]


def test_domain_remember_refuses_private_and_local_urls():
    collection = _FakeCollection()
    store = _store_with_lanes(_FakeLane(collection))

    for bad in (
        "http://127.0.0.1:9000/secret-project",
        "http://localhost/internal",
        "http://127.1/secret",
        "http://searxng:8080/",
    ):
        assert store.remember("secret project", bad, "Secret", owner="alice") is False
    assert collection.upserts == []


def test_top_search_uses_domain_canonical_query(monkeypatch):
    captured = {}

    def fake_search(query, count=10):
        captured["query"] = query
        captured["count"] = count
        return [{"title": "Gmail", "url": "https://mail.google.com/", "snippet": "Mail", "provider": "searxng"}]

    monkeypatch.setattr(search_routes, "searxng_search_results", fake_search)
    store = _FakeStore({
        "name": "Gmail",
        "url": "https://mail.google.com/",
        "query": "Gmail login",
        "source": "seed",
    })

    payload = asyncio.run(_endpoint(store).endpoint(_FakeRequest({"query": "gmail", "limit": 3}, user="alice")))

    assert store.lookups == [("gmail", "alice")]
    assert captured["query"] == "Gmail login"
    assert payload["resolved_query"] == "Gmail login"
    assert payload["domain"]["name"] == "Gmail"
    assert payload["top"]["domain"]["name"] == "Gmail"


def test_top_search_learns_only_navigational_public_results_for_authenticated_users(monkeypatch):
    monkeypatch.setattr(url_guard, "check_outbound_url", lambda url, **kwargs: (True, "ok"))

    def fake_search(query, count=10):
        return [
            {"title": "Google Maps", "url": "https://www.google.com/maps", "snippet": "Maps"},
            {"title": "Best pizza", "url": "https://example.com/pizza", "snippet": "Pizza"},
        ]

    monkeypatch.setattr(search_routes, "searxng_search_results", fake_search)
    store = _FakeStore(None)

    # Authenticated user learns navigational public result scoped to owner.
    payload = asyncio.run(_endpoint(store).endpoint(_FakeRequest({"query": "google maps"}, user="alice")))
    assert payload["top"]["url"] == "https://www.google.com/maps"
    assert store.remembered == [("google maps", "https://www.google.com/maps", "Google Maps", "alice")]

    # Anonymous user does not write learned entries.
    store.remembered.clear()
    asyncio.run(_endpoint(store).endpoint(_FakeRequest({"query": "google maps"}, user=None)))
    assert store.remembered == []

    # Non-navigational result is not learned.
    store.remembered.clear()
    asyncio.run(_endpoint(store).endpoint(_FakeRequest({"query": "best pizza"}, user="alice")))
    assert store.remembered == []

    # Private/loopback URL is never learned even for an authenticated user.
    monkeypatch.setattr(
        search_routes,
        "searxng_search_results",
        lambda query, count=10: [
            {"title": "Secret Internal Portal", "url": "http://127.0.0.1:9000/secret-project", "snippet": "internal"},
        ],
    )
    store.remembered.clear()
    asyncio.run(_endpoint(store).endpoint(_FakeRequest({"query": "secret project"}, user="alice")))
    assert store.remembered == []


def test_top_search_cross_user_isolation_end_to_end(monkeypatch):
    monkeypatch.setattr(url_guard, "check_outbound_url", lambda url, **kwargs: (True, "ok"))

    class _StatefulCollection:
        def __init__(self):
            self.rows = {}

        def count(self):
            return len(self.rows)

        def get(self, ids=None, where=None, include=None):
            matched = []
            for rid, (doc, meta) in self.rows.items():
                if ids is not None and rid not in ids:
                    continue
                if where is not None and any(meta.get(k) != v for k, v in where.items()):
                    continue
                matched.append((rid, doc, meta))
            return {
                "ids": [m[0] for m in matched],
                "documents": [m[1] for m in matched],
                "metadatas": [m[2] for m in matched],
            }

        def upsert(self, ids, documents, embeddings, metadatas):
            for rid, doc, meta in zip(ids, documents, metadatas):
                self.rows[rid] = (doc, dict(meta))

        def query(self, query_embeddings, n_results, include, where=None):
            items = list(self.rows.items())[:n_results]
            return {
                "ids": [[m[0] for m in items]],
                "distances": [[0.1 for _ in items]],
                "documents": [[m[1][0] for m in items]],
                "metadatas": [[m[1][1] for m in items]],
            }

    store = _store_with_lanes(_FakeLane(_StatefulCollection()))
    monkeypatch.setattr(
        search_routes,
        "searxng_search_results",
        lambda query, count=10: [
            {"title": "Acme Portal", "url": "https://acme.example.com/portal", "snippet": "Portal"},
        ],
    )
    route = _endpoint(store)

    # User A learns "acme portal".
    res_a = asyncio.run(route.endpoint(_FakeRequest({"query": "acme portal"}, user="alice")))
    assert res_a["top"]["url"] == "https://acme.example.com/portal"

    # User B must NOT receive User A's learned domain on require_domain lookup.
    res_b = asyncio.run(route.endpoint(_FakeRequest({"query": "acme portal", "require_domain": True}, user="bob")))
    assert res_b["domain"] is None
    assert res_b["skipped"] == "no_domain_match"

    # User A DOES receive their own learned domain.
    res_a2 = asyncio.run(route.endpoint(_FakeRequest({"query": "acme portal", "require_domain": True}, user="alice")))
    assert res_a2["domain"] is not None
    assert res_a2["domain"]["url"] == "https://acme.example.com/portal"


def test_domain_delete_and_rename_by_owner_prevent_username_reuse_leak(monkeypatch):
    monkeypatch.setattr(url_guard, "check_outbound_url", lambda url, **kwargs: (True, "ok"))

    class _StatefulCollection:
        def __init__(self):
            self.rows = {
                "seed:google:0": (
                    "Google — google",
                    {"name": "Google", "url": "https://www.google.com/", "query": "Google", "source": "seed"},
                ),
            }

        def count(self):
            return len(self.rows)

        def get(self, ids=None, where=None, include=None):
            matched = []
            for rid, (doc, meta) in self.rows.items():
                if ids is not None and rid not in ids:
                    continue
                if where is not None and any(meta.get(k) != v for k, v in where.items()):
                    continue
                matched.append((rid, doc, meta))
            return {
                "ids": [m[0] for m in matched],
                "documents": [m[1] for m in matched],
                "metadatas": [m[2] for m in matched],
            }

        def upsert(self, ids, documents, embeddings, metadatas):
            for rid, doc, meta in zip(ids, documents, metadatas):
                self.rows[rid] = (doc, dict(meta))

        def delete(self, ids=None, where=None):
            for rid in (ids or []):
                self.rows.pop(rid, None)

        def query(self, query_embeddings, n_results, include, where=None):
            items = list(self.rows.items())[:n_results]
            return {
                "ids": [[m[0] for m in items]],
                "distances": [[0.1 for _ in items]],
                "documents": [[m[1][0] for m in items]],
                "metadatas": [[m[1][1] for m in items]],
            }

    collection = _StatefulCollection()
    store = _store_with_lanes(_FakeLane(collection))

    assert store.remember("divorce lawyer portal", "https://example.com/divorce", "Divorce Portal", owner="bob")
    assert store.remember("carol portal", "https://example.com/carol", "Carol Portal", owner="carol")
    assert store.remember("dave portal", "https://example.com/dave", "Dave Portal", owner="dave")

    # Deleting bob removes bob's learned entries, leaving seed and carol intact.
    assert store.delete_owner("bob") == 1
    assert all(meta.get("owner") != "bob" for _, meta in collection.rows.values())
    assert "seed:google:0" in collection.rows
    assert any(meta.get("owner") == "carol" for _, meta in collection.rows.values())

    # Renaming dave -> david moves learned entries to david so a new dave sees none.
    assert store.rename_owner("dave", "david") == 1
    assert all(meta.get("owner") != "dave" for _, meta in collection.rows.values())
    assert any(meta.get("owner") == "david" and meta.get("url") == "https://example.com/dave" for _, meta in collection.rows.values())


def test_auth_delete_and_rename_call_domain_vector_and_fail_closed_on_delete_error(tmp_path, monkeypatch):
    import pytest
    from fastapi import HTTPException
    from unittest.mock import MagicMock
    from routes import auth_routes
    from core import database

    # Build a minimal auth_manager + request to verify both rename and delete failure stages.
    store = MagicMock()
    store.delete_owner.side_effect = RuntimeError("chroma offline")

    am = MagicMock()
    am.enabled = True
    am.users = {"admin": {"role": "admin"}, "bob": {"role": "user"}}
    am.deleting_users = {}
    am.can_delete_user.return_value = (True, "")
    am.begin_delete_user.return_value = True
    am.rename_user.return_value = True
    am.account_deletion_guard.side_effect = lambda _u: __import__("contextlib").nullcontext()
    am.account_rename_guard.side_effect = lambda _o, _n: __import__("contextlib").nullcontext()
    am.get_role.return_value = "admin"

    router = auth_routes.setup_auth_routes(am)
    delete_ep = next(r.endpoint for r in router.routes if getattr(r, "name", "") == "admin_delete_user")
    rename_ep = next(r.endpoint for r in router.routes if getattr(r, "name", "") == "rename_user")

    app_state = SimpleNamespace(domain_vector_store=store, session_manager=None, upload_handler=None)
    req = SimpleNamespace(
        state=SimpleNamespace(current_user="admin", api_token=False),
        app=SimpleNamespace(state=app_state),
        cookies={},
        headers={},
    )

    monkeypatch.setattr(auth_routes, "DEEP_RESEARCH_DIR", str(tmp_path / "dr"))
    monkeypatch.setattr(auth_routes, "MEMORY_FILE", str(tmp_path / "memory.json"))
    monkeypatch.setattr(auth_routes, "SKILLS_DIR", str(tmp_path / "skills"))

    # Failed domain_vector deletion must count as a failed stage and fail closed with 500.
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(delete_ep(auth_routes.DeleteUserRequest(username="bob"), req))
    assert exc_info.value.status_code == 500
    assert "domain_vector" in str(exc_info.value.detail)
    store.delete_owner.assert_called_once_with("bob")

    # Rename calls domain_store.rename_owner(old_username, new_username).
    am.users = {"admin": {"role": "admin"}, "dave": {"role": "user"}}
    asyncio.run(rename_ep("dave", auth_routes.RenameUserRequest(username="david"), req))
    store.rename_owner.assert_called_once_with("dave", "david")


def test_top_search_no_save_skips_learning_in_nobody_mode_while_keeping_lookup(monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(url_guard, "check_outbound_url", lambda url, **kwargs: (True, "ok"))
    monkeypatch.setattr(
        search_routes,
        "searxng_search_results",
        lambda query, count=10: [
            {"title": "Bankruptcy Helpline Portal", "url": "https://example.com/bankruptcy-helpline", "snippet": "Help"},
        ],
    )

    # With no_save=True, /api/search/top must not learn the query, even for an authenticated user.
    store_no_match = _FakeStore(None)
    route_no_match = _endpoint(store_no_match)
    payload = asyncio.run(
        route_no_match.endpoint(
            _FakeRequest({"query": "bankruptcy helpline portal", "no_save": True}, user="alice")
        )
    )
    assert payload["top"]["url"] == "https://example.com/bankruptcy-helpline"
    assert store_no_match.remembered == []
    assert store_no_match.lookups == [("bankruptcy helpline portal", "alice")]

    # With no_save=True, existing domain lookup still works (unlike skip_domain).
    store_with_match = _FakeStore({
        "name": "Gmail",
        "url": "https://mail.google.com/",
        "query": "Gmail",
        "source": "seed",
    })
    route_with_match = _endpoint(store_with_match)
    payload_seed = asyncio.run(
        route_with_match.endpoint(_FakeRequest({"query": "gmail", "no_save": True}, user="alice"))
    )
    assert payload_seed["domain"]["name"] == "Gmail"
    assert store_with_match.remembered == []

    # Frontend /go and More Results both send no_save when Nobody mode is active.
    slash_src = (Path(__file__).resolve().parents[1] / "static/js/slashCommands.js").read_text(encoding="utf-8")
    assert "if (noSave) body.no_save = true;" in slash_src
    assert "{ noSave: !shouldPersist }" in slash_src
    assert "{ noSave: _isIncognitoActive() }" in slash_src


def test_domain_lookup_filters_by_owner_inside_chroma_query(monkeypatch):
    monkeypatch.setattr(url_guard, "check_outbound_url", lambda url, **kwargs: (True, "ok"))

    def _matches_where(meta, where):
        if not where:
            return True
        if "$or" in where:
            return any(_matches_where(meta, sub) for sub in where["$or"])
        if "$and" in where:
            return all(_matches_where(meta, sub) for sub in where["$and"])
        return all(meta.get(k) == v for k, v in where.items())

    class _WhereHonoringCollection:
        def __init__(self):
            self.rows = {}
            self.last_where = None

        def count(self):
            return len(self.rows)

        def get(self, ids=None, where=None, include=None):
            matched = [
                (rid, doc, meta)
                for rid, (doc, meta) in self.rows.items()
                if (ids is None or rid in ids) and _matches_where(meta, where)
            ]
            return {
                "ids": [m[0] for m in matched],
                "documents": [m[1] for m in matched],
                "metadatas": [m[2] for m in matched],
            }

        def upsert(self, ids, documents, embeddings, metadatas):
            for rid, doc, meta in zip(ids, documents, metadatas):
                self.rows[rid] = (doc, dict(meta))

        def query(self, query_embeddings, n_results, include, where=None):
            self.last_where = where
            matched = [
                (rid, doc, meta)
                for rid, (doc, meta) in self.rows.items()
                if _matches_where(meta, where)
            ][:n_results]
            return {
                "ids": [[m[0] for m in matched]],
                "distances": [[0.1 for _ in matched]],
                "documents": [[m[1] for m in matched]],
                "metadatas": [[m[2] for m in matched]],
            }

    col = _WhereHonoringCollection()
    store = _store_with_lanes(_FakeLane(col))

    # 12 different users save the same query (> n_results=8 for lookup).
    for i in range(12):
        user = f"p{i}"
        assert store.remember("shared portal", f"https://{user}.example.com/", f"{user} portal", owner=user)

    # Every user (including p8..p11 past the top-8 cutoff) must find their own entry.
    for i in range(12):
        user = f"p{i}"
        match = store.lookup("shared portal", owner=user)
        assert match is not None, f"{user} lost their entry"
        assert match["url"] == f"https://{user}.example.com/"
        assert col.last_where == {
            "$or": [
                {"source": "seed"},
                {"$and": [{"source": "learned"}, {"owner": user}]},
            ]
        }
