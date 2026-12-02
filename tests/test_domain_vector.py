"""Tests for the Chroma-backed domain alias index and top-result lookup."""

import asyncio

from routes.search import search_routes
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

    def lookup(self, query):
        self.lookups.append(query)
        return self.match

    def remember(self, query, url, title=""):
        self.remembered.append((query, url, title))
        return True


class _FakeRequest:
    def __init__(self, payload):
        self._payload = payload
        self.query_params = {}
        self.headers = {"content-type": "application/json"}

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


def test_domain_remember_upserts_a_learned_alias():
    collection = _FakeCollection()
    store = _store_with_lanes(_FakeLane(collection))

    assert store.remember("  Google Maps  ", "https://www.google.com/maps", "Google Maps") is True

    row = collection.upserts[0]
    assert row["ids"][0].startswith("learn:")
    assert row["documents"][0] == "Google Maps — Google Maps"
    assert row["metadatas"][0]["source"] == "learned"
    assert row["metadatas"][0]["query"] == "Google Maps"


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

    payload = asyncio.run(_endpoint(store).endpoint(_FakeRequest({"query": "gmail", "limit": 3})))

    assert store.lookups == ["gmail"]
    assert captured["query"] == "Gmail login"
    assert payload["resolved_query"] == "Gmail login"
    assert payload["domain"]["name"] == "Gmail"
    assert payload["top"]["domain"]["name"] == "Gmail"


def test_top_search_learns_only_navigational_results(monkeypatch):
    def fake_search(query, count=10):
        return [
            {"title": "Google Maps", "url": "https://www.google.com/maps", "snippet": "Maps"},
            {"title": "Best pizza", "url": "https://example.com/pizza", "snippet": "Pizza"},
        ]

    monkeypatch.setattr(search_routes, "searxng_search_results", fake_search)
    store = _FakeStore(None)

    payload = asyncio.run(_endpoint(store).endpoint(_FakeRequest({"query": "google maps"})))
    assert payload["top"]["url"] == "https://www.google.com/maps"
    assert store.remembered == [("google maps", "https://www.google.com/maps", "Google Maps")]

    store.remembered.clear()
    asyncio.run(_endpoint(store).endpoint(_FakeRequest({"query": "best pizza"})))
    assert store.remembered == []
