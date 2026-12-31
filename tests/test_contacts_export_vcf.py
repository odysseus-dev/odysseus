import asyncio
import json
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

import routes.contacts.contacts_routes as contacts_mod
from routes.contacts.contacts_routes import _build_vcard, _contacts_to_vcf, _parse_vcards
from src.api_token_capabilities import ALL_API_TOKEN_SCOPES, authorize_api_token_route

ROOT = Path(__file__).resolve().parents[1]


def test_build_vcard_uses_ios_friendly_v3_fields():
    card = _build_vcard(
        "Ada Lovelace",
        "",
        uid="uid-1",
        emails=["ada@example.com", "ada2@example.com"],
        phones=["+46 70 123 45 67"],
        address="12 Storgatan, Stockholm",
    )
    assert "BEGIN:VCARD\r\n" in card
    assert "VERSION:3.0" in card
    assert "FN:Ada Lovelace" in card
    assert "N:Lovelace;Ada;;;" in card
    assert "EMAIL;TYPE=INTERNET:ada@example.com" in card
    assert "EMAIL;TYPE=INTERNET:ada2@example.com" in card
    assert "TEL;TYPE=CELL:+46 70 123 45 67" in card
    assert "ADR:;;12 Storgatan\\, Stockholm;;;;" in card
    assert card.rstrip().endswith("END:VCARD")


def test_contacts_to_vcf_separates_cards_for_apple_contacts():
    text = _contacts_to_vcf([
        {"uid": "a", "name": "Alice", "emails": ["alice@example.com"]},
        {"uid": "b", "name": "Bob", "emails": ["bob@example.com"], "address": "Main 1"},
    ])
    assert text.count("BEGIN:VCARD") == 2
    assert text.count("END:VCARD") == 2
    # Apple Contacts rejects a blank line between cards.
    assert "END:VCARD\r\nBEGIN:VCARD" in text
    assert "END:VCARD\r\n\r\nBEGIN:VCARD" not in text
    assert "ADR:;;Main 1;;;;" in text
    assert text.endswith("END:VCARD\r\n")


def test_contacts_to_vcf_empty_returns_empty_string():
    assert _contacts_to_vcf([]) == ""


def test_contacts_to_vcf_roundtrips_special_chars_and_multiple_fields():
    source = [
        {
            "uid": "u-1",
            "name": "Åsa Öström, Jr.",
            "emails": ["asa@example.se", "asa.work@example.se"],
            "phones": ["+46 70 123 45 67", "+46 8 555 0100"],
            "address": "12 Storgatan, Apt 4; Floor 2, Stockholm",
        },
        {
            "uid": "u-2",
            "name": "Sekisui House; R\\D",
            "emails": ["info@sekisui.example", "sales@sekisui.example"],
            "phones": ["+81 3-5555-0199", "+81 90-1234-5678"],
            "address": "1-1-88 Oyodonaka, Kita-ku\\Osaka",
        },
        {
            "uid": "u-3",
            "name": "José García",
            "emails": ["jose@example.es"],
            "phones": ["+34 600 111 222", "+34 91 000 1111"],
            "address": "",
        },
    ]

    vcf = _contacts_to_vcf(source)
    assert vcf.count("BEGIN:VCARD") == 3
    assert vcf.count("VERSION:3.0") == 3
    assert "END:VCARD\r\n\r\nBEGIN:VCARD" not in vcf

    parsed = _parse_vcards(vcf)
    assert parsed == source


def test_contacts_export_uses_the_carddav_form():
    js = (ROOT / "static/js/settings/integrations/forms/carddav.js").read_text(encoding="utf-8")
    assert "/api/contacts/export?format=" in js
    assert "Export .vcf" in js
    assert "cm-export-vcf-btn" in js


def _make_contacts_app(monkeypatch, tmp_path, *, current_user="admin", is_admin_fn=None):
    monkeypatch.setattr(contacts_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(contacts_mod, "LOCAL_CONTACTS_FILE", tmp_path / "contacts.json")
    monkeypatch.setattr(contacts_mod, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(
        contacts_mod,
        "_contact_cache",
        {"contacts": [], "by_owner": {}, "fetched_at": None, "failed_at": None},
    )
    app = FastAPI()
    admin_check = is_admin_fn or (lambda user: user == "admin")
    app.state.auth_manager = SimpleNamespace(is_configured=True, is_admin=admin_check)

    @app.middleware("http")
    async def inject_user(request, call_next):
        if current_user is not None:
            request.state.current_user = current_user
        return await call_next(request)

    app.include_router(contacts_mod.setup_contacts_routes())
    return app


@pytest.mark.asyncio
async def test_export_routes_headers_and_roundtrip(monkeypatch, tmp_path):
    app = _make_contacts_app(monkeypatch, tmp_path)
    seed = [
        {
            "uid": "c-1",
            "name": "Ada, Countess",
            "emails": ["ada@example.com", "ada.alt@example.com"],
            "phones": ["+44 20 7946 0958", "+44 7700 900077"],
            "address": "10 Downing St; London",
        },
        {
            "uid": "c-2",
            "name": "Grace Hopper",
            "emails": ["grace@example.com"],
            "phones": ["+1 202 555 0142"],
            "address": "Arlington, VA",
        },
    ]
    (tmp_path / "contacts.json").write_text(json.dumps({"contacts": seed}), encoding="utf-8")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res_vcf = await client.get("/api/contacts/export?format=vcf")
        assert res_vcf.status_code == 200
        assert res_vcf.headers["content-type"].startswith("text/vcard")
        assert res_vcf.headers["content-disposition"].startswith('attachment; filename="odysseus-contacts-')
        assert res_vcf.headers["content-disposition"].endswith('.vcf"')
        assert res_vcf.headers["cache-control"] == "no-store, max-age=0"
        assert res_vcf.headers["content-encoding"] == "identity"
        assert _parse_vcards(res_vcf.text) == seed

        res_inline = await client.get("/api/contacts/export?format=vcf&inline=true")
        assert res_inline.status_code == 200
        assert res_inline.headers["content-disposition"].startswith('inline; filename="odysseus-contacts-')

        res_csv = await client.get("/api/contacts/export?format=csv&inline=true")
        assert res_csv.status_code == 200
        assert res_csv.headers["content-type"].startswith("text/csv")
        assert res_csv.headers["content-disposition"].startswith('attachment; filename="odysseus-contacts-')
        assert res_csv.headers["content-disposition"].endswith('.csv"')

        res_dot_vcf = await client.get("/api/contacts/export.vcf")
        assert res_dot_vcf.status_code == 200
        assert res_dot_vcf.headers["content-type"] == "application/octet-stream"
        assert res_dot_vcf.headers["content-disposition"] == 'attachment; filename="odysseus-contacts.vcf"'
        assert res_dot_vcf.headers["cache-control"] == "no-store, max-age=0"
        assert res_dot_vcf.headers["content-encoding"] == "identity"
        assert _parse_vcards(res_dot_vcf.text) == seed

        res_bad = await client.get("/api/contacts/export?format=xml")
        assert res_bad.status_code == 422


@pytest.mark.asyncio
async def test_export_routes_require_admin_and_keep_owner_isolation(monkeypatch, tmp_path):
    (tmp_path / "contacts.json").write_text(
        json.dumps({
            "contacts": [
                {"uid": "op-1", "name": "Operator Private", "emails": ["op@example.com"]},
                {"uid": "s1", "name": "Owner One", "emails": ["one@example.com"], "owner": "sft_one"},
                {"uid": "s2", "name": "Owner Two", "emails": ["two@example.com"], "owner": "sft_two"},
            ]
        }),
        encoding="utf-8",
    )

    unauth_app = _make_contacts_app(monkeypatch, tmp_path, current_user=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=unauth_app), base_url="http://test") as client:
        for path in ("/api/contacts/export", "/api/contacts/export.vcf", "/api/contacts/list"):
            assert (await client.get(path)).status_code == 403

    non_admin_app = _make_contacts_app(monkeypatch, tmp_path, current_user="guest")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=non_admin_app), base_url="http://test") as client:
        for path in ("/api/contacts/export", "/api/contacts/export.vcf", "/api/contacts/list"):
            assert (await client.get(path)).status_code == 403

    owner_app = _make_contacts_app(
        monkeypatch,
        tmp_path,
        current_user="sft_one",
        is_admin_fn=lambda user: user == "sft_one",
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=owner_app), base_url="http://test") as client:
        for path in ("/api/contacts/export", "/api/contacts/export.vcf"):
            res = await client.get(path)
            assert res.status_code == 200
            parsed = _parse_vcards(res.text)
            assert [c["uid"] for c in parsed] == ["s1"]


def test_export_vcf_route_denied_for_api_tokens_by_default():
    assert not authorize_api_token_route("GET", "/api/contacts/export", ALL_API_TOKEN_SCOPES).allowed
    assert not authorize_api_token_route("GET", "/api/contacts/export.vcf", ALL_API_TOKEN_SCOPES).allowed


@pytest.mark.asyncio
async def test_list_contacts_serves_cached_snapshot_and_refreshes_carddav_in_background(monkeypatch, tmp_path):
    app = _make_contacts_app(monkeypatch, tmp_path)
    (tmp_path / "settings.json").write_text(
        json.dumps({"carddav_url": "https://dav.example.com/addressbooks/admin"}),
        encoding="utf-8",
    )
    stale_contact = {"uid": "c-stale", "name": "Cached Contact", "emails": ["cached@example.com"], "phones": [], "address": ""}
    fresh_contact = {"uid": "c-fresh", "name": "Fresh Contact", "emails": ["fresh@example.com"], "phones": [], "address": ""}
    stale_time = datetime.utcnow() - timedelta(seconds=90)
    contacts_mod._contact_cache["contacts"] = [stale_contact]
    contacts_mod._contact_cache["fetched_at"] = stale_time
    contacts_mod._contact_cache["by_owner"] = {"admin": {"contacts": [stale_contact], "fetched_at": stale_time}}

    refresh_started = threading.Event()
    refresh_calls = []

    def fake_fetch(*, force=False, owner=None):
        refresh_calls.append((force, owner))
        contacts_mod._contact_cache["contacts"] = [fresh_contact]
        contacts_mod._contact_cache["fetched_at"] = datetime.utcnow()
        contacts_mod._contact_cache["by_owner"]["admin"] = {
            "contacts": [fresh_contact],
            "fetched_at": contacts_mod._contact_cache["fetched_at"],
        }
        refresh_started.set()
        return [fresh_contact]

    monkeypatch.setattr(contacts_mod, "_fetch_contacts", fake_fetch)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get("/api/contacts/list")
        assert res.status_code == 200
        body = res.json()
        assert body["cached"] is True
        assert body["contacts"] == [stale_contact]
        assert body["count"] == 1
        assert refresh_started.wait(timeout=2.0), "expected background CardDAV refresh to run"
        assert refresh_calls == [(True, "admin")]

        res_uncached = await client.get("/api/contacts/list?cached=false")
        assert res_uncached.status_code == 200
        body_uncached = res_uncached.json()
        assert "cached" not in body_uncached
        assert body_uncached["contacts"] == [fresh_contact]


@pytest.mark.asyncio
async def test_list_contacts_skips_invalidated_cache_snapshot(monkeypatch, tmp_path):
    app = _make_contacts_app(monkeypatch, tmp_path)
    (tmp_path / "settings.json").write_text(
        json.dumps({"carddav_url": "https://dav.example.com/addressbooks/admin"}),
        encoding="utf-8",
    )
    stale_contact = {"uid": "c-old", "name": "Old Contact", "emails": ["old@example.com"], "phones": [], "address": ""}
    fresh_contact = {"uid": "c-new", "name": "New Contact", "emails": ["new@example.com"], "phones": [], "address": ""}
    contacts_mod._contact_cache["contacts"] = [stale_contact]
    contacts_mod._contact_cache["fetched_at"] = None

    monkeypatch.setattr(contacts_mod, "_fetch_contacts", lambda *, force=False, owner=None: [fresh_contact])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get("/api/contacts/list")
        assert res.status_code == 200
        body = res.json()
        assert "cached" not in body
        assert body["contacts"] == [fresh_contact]


@pytest.mark.asyncio
async def test_list_contacts_cached_path_isolates_owners(monkeypatch, tmp_path):
    (tmp_path / "settings.json").write_text(
        json.dumps({"carddav_url": "https://dav.example.com/addressbooks/admin"}),
        encoding="utf-8",
    )
    (tmp_path / "contacts.json").write_text(
        json.dumps({
            "contacts": [
                {"uid": "s1", "name": "Scoped One", "emails": ["s1@example.com"], "owner": "sft_one"},
                {"uid": "a1", "name": "Admin A Private", "emails": ["a1@example.com"], "owner": "admin_a"},
            ]
        }),
        encoding="utf-8",
    )
    sft_app = _make_contacts_app(
        monkeypatch,
        tmp_path,
        current_user="sft_one",
        is_admin_fn=lambda user: user == "sft_one",
    )
    contacts_mod._contact_cache["contacts"] = [
        {"uid": "op-carddav", "name": "Operator CardDAV", "emails": ["op@example.com"], "phones": [], "address": ""},
        {"uid": "s2", "name": "Other SFT", "emails": ["s2@example.com"], "phones": [], "address": "", "owner": "sft_two"},
    ]
    contacts_mod._contact_cache["fetched_at"] = datetime.utcnow()

    assert contacts_mod._cached_contacts("sft_one") == []
    assert [c["uid"] for c in contacts_mod._cached_contacts("admin_b")] == ["op-carddav"]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=sft_app), base_url="http://test") as client:
        res = await client.get("/api/contacts/list")
        assert res.status_code == 200
        body = res.json()
        assert "cached" not in body
        assert [c["uid"] for c in body["contacts"]] == ["s1"]


class _FakeCardDavServer:
    """Minimal in-memory CardDAV server for real HTTP regression tests."""

    def __init__(self, cards):
        self.cards = dict(cards)
        self.reports = 0
        self.delay = 0.0
        self.down = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body=b""):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                return self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")

            def do_REPORT(self):
                self._body()
                outer.reports += 1
                snap = dict(outer.cards)
                if outer.delay:
                    time.sleep(outer.delay)
                if outer.down:
                    return self._send(503)
                rows = "".join(
                    f"<D:response><D:href>/book/{u}.vcf</D:href><D:propstat><D:prop>"
                    f"<C:address-data>{c}</C:address-data></D:prop></D:propstat></D:response>"
                    for u, c in snap.items()
                )
                payload = (
                    '<?xml version="1.0"?><D:multistatus xmlns:D="DAV:" '
                    f'xmlns:C="urn:ietf:params:xml:ns:carddav">{rows}</D:multistatus>'
                ).encode("utf-8")
                self._send(207, payload)

            def do_GET(self):
                if outer.delay:
                    time.sleep(outer.delay)
                if outer.down:
                    return self._send(503)
                self._send(200, "\r\n".join(outer.cards.values()).encode("utf-8"))

            def do_PUT(self):
                uid = self.path.rsplit("/", 1)[1].removesuffix(".vcf")
                outer.cards[uid] = self._body()
                self._send(201)

            def do_DELETE(self):
                uid = self.path.rsplit("/", 1)[1].removesuffix(".vcf")
                outer.cards.pop(uid, None)
                self._send(204)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/book"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=2.0)


def _vcard(uid, name, tel="+1 100"):
    return (
        f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\n"
        f"EMAIL:{uid}@example.com\r\nTEL:{tel}\r\nEND:VCARD\r\n"
    )


def _make_carddav_app(monkeypatch, tmp_path, *, dav_url="", local_contacts=()):
    monkeypatch.setattr(contacts_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(contacts_mod, "LOCAL_CONTACTS_FILE", tmp_path / "contacts.json")
    monkeypatch.setattr(contacts_mod, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(
        contacts_mod,
        "_contact_cache",
        {"contacts": [], "by_owner": {}, "fetched_at": None, "failed_at": None},
    )
    (tmp_path / "contacts.json").write_text(json.dumps({"contacts": list(local_contacts)}), encoding="utf-8")
    (tmp_path / "settings.json").write_text(
        json.dumps({"carddav_url": dav_url} if dav_url else {}),
        encoding="utf-8",
    )
    app = FastAPI()
    app.state.auth_manager = SimpleNamespace(is_configured=True, is_admin=lambda user: user != "guest")

    @app.middleware("http")
    async def inject_header_user(request, call_next):
        request.state.current_user = request.headers.get("x-user", "admin")
        return await call_next(request)

    app.include_router(contacts_mod.setup_contacts_routes())
    return app


def _age_contact_cache(seconds: int):
    delta = timedelta(seconds=seconds)
    cache = contacts_mod._contact_cache
    for key in ("fetched_at", "failed_at"):
        if cache.get(key):
            cache[key] -= delta
    for entry in (cache.get("by_owner") or {}).values():
        if entry.get("fetched_at"):
            entry["fetched_at"] -= delta


async def _wait_fetch_idle(timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    await asyncio.sleep(0.05)
    while contacts_mod._contact_fetch_lock.locked():
        if time.monotonic() > deadline:
            raise TimeoutError("contact fetch lock did not release in time")
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_carddav_list_refreshes_synchronously_when_snapshot_exceeds_stale_cap(monkeypatch, tmp_path):
    dav = _FakeCardDavServer({"a": _vcard("a", "Alice", "+1 OLD")})
    try:
        app = _make_carddav_app(monkeypatch, tmp_path, dav_url=dav.url)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            first = await client.get("/api/contacts/list")
            assert first.status_code == 200
            assert first.json()["contacts"][0]["phones"] == ["+1 OLD"]

            _age_contact_cache(86400)
            dav.cards["a"] = _vcard("a", "Alice", "+1 NEW")

            refreshed = await client.get("/api/contacts/list")
            assert refreshed.status_code == 200
            body = refreshed.json()
            assert "cached" not in body
            row = body["contacts"][0]
            assert row["phones"] == ["+1 NEW"]

            edit = await client.put(
                "/api/contacts/a",
                json={
                    "name": "Alice Renamed",
                    "emails": row["emails"],
                    "phones": row["phones"],
                    "address": row["address"],
                },
            )
            assert edit.status_code == 200
            assert "TEL;TYPE=CELL:+1 NEW" in dav.cards["a"]
            assert "+1 OLD" not in dav.cards["a"]
    finally:
        await _wait_fetch_idle()
        dav.close()


@pytest.mark.asyncio
async def test_carddav_list_uncached_waits_for_running_background_refresh(monkeypatch, tmp_path):
    dav = _FakeCardDavServer({"a": _vcard("a", "Alice", "+1 OLD")})
    try:
        app = _make_carddav_app(monkeypatch, tmp_path, dav_url=dav.url)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            await client.get("/api/contacts/list")
            _age_contact_cache(90)
            dav.cards["a"] = _vcard("a", "Alice", "+1 NEW")
            dav.delay = 0.35

            cached_res = await client.get("/api/contacts/list")
            assert cached_res.status_code == 200
            assert cached_res.json()["cached"] is True
            assert cached_res.json()["contacts"][0]["phones"] == ["+1 OLD"]

            uncached_res = await client.get("/api/contacts/list?cached=false")
            assert uncached_res.status_code == 200
            assert "cached" not in uncached_res.json()
            assert uncached_res.json()["contacts"][0]["phones"] == ["+1 NEW"]
    finally:
        await _wait_fetch_idle()
        dav.close()


@pytest.mark.asyncio
async def test_carddav_config_switch_clears_old_account_after_ownerless_fetch_and_inflight_refresh(monkeypatch, tmp_path):
    dav1 = _FakeCardDavServer({"a": _vcard("a", "Old Account")})
    dav2 = _FakeCardDavServer({"z": _vcard("z", "New Account")})
    try:
        app = _make_carddav_app(monkeypatch, tmp_path, dav_url=dav1.url)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert [c["name"] for c in (await client.get("/api/contacts/list")).json()["contacts"]] == ["Old Account"]
            _age_contact_cache(61)

            # Switch account and trigger ownerless refresh (like email_helpers).
            await client.put("/api/contacts/config", json={"carddav_url": dav2.url})
            contacts_mod._fetch_contacts()
            assert [c["name"] for c in (await client.get("/api/contacts/list")).json()["contacts"]] == ["New Account"]

        # Switch back to dav1, then switch to dav2 while a slow background refresh on dav1 is in flight.
        app2 = _make_carddav_app(monkeypatch, tmp_path, dav_url=dav1.url)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://test") as client:
            assert [c["name"] for c in (await client.get("/api/contacts/list")).json()["contacts"]] == ["Old Account"]
            _age_contact_cache(61)
            dav1.delay = 0.4

            await client.get("/api/contacts/list")
            await client.put("/api/contacts/config", json={"carddav_url": dav2.url})
            await _wait_fetch_idle()
            _age_contact_cache(61)

            after = await client.get("/api/contacts/list")
            assert after.status_code == 200
            assert [c["name"] for c in after.json()["contacts"]] == ["New Account"]
    finally:
        await _wait_fetch_idle()
        dav1.close()
        dav2.close()


@pytest.mark.asyncio
async def test_carddav_delete_after_ttl_does_not_resurrect_in_list(monkeypatch, tmp_path):
    dav = _FakeCardDavServer({"a": _vcard("a", "Alice"), "b": _vcard("b", "Bob")})
    try:
        app = _make_carddav_app(monkeypatch, tmp_path, dav_url=dav.url)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert sorted(c["name"] for c in (await client.get("/api/contacts/list")).json()["contacts"]) == ["Alice", "Bob"]
            _age_contact_cache(61)

            res_del = await client.delete("/api/contacts/b")
            assert res_del.status_code == 200
            assert res_del.json()["success"] is True

            res_list = await client.get("/api/contacts/list")
            assert [c["name"] for c in res_list.json()["contacts"]] == ["Alice"]
    finally:
        await _wait_fetch_idle()
        dav.close()


@pytest.mark.asyncio
async def test_carddav_list_within_ttl_does_not_refetch(monkeypatch, tmp_path):
    dav = _FakeCardDavServer({"a": _vcard("a", "Alice")})
    try:
        app = _make_carddav_app(monkeypatch, tmp_path, dav_url=dav.url)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            await client.get("/api/contacts/list")
            await _wait_fetch_idle()
            dav.reports = 0

            for _ in range(10):
                res = await client.get("/api/contacts/list")
                assert res.status_code == 200
                assert [c["name"] for c in res.json()["contacts"]] == ["Alice"]
            await _wait_fetch_idle()
            assert dav.reports == 0
    finally:
        await _wait_fetch_idle()
        dav.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("export_path", ["/api/contacts/export?format=vcf", "/api/contacts/export.vcf"])
async def test_carddav_export_waits_for_running_refresh_and_includes_new_contact(monkeypatch, tmp_path, export_path):
    dav = _FakeCardDavServer({"a": _vcard("a", "Alice")})
    try:
        app = _make_carddav_app(monkeypatch, tmp_path, dav_url=dav.url)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            await client.get("/api/contacts/list")
            _age_contact_cache(90)
            dav.cards["n"] = _vcard("n", "New Person")
            dav.delay = 0.4

            # Trigger stale-while-revalidate background refresh, then export immediately.
            cached_res = await client.get("/api/contacts/list")
            assert cached_res.json()["cached"] is True

            export_res = await client.get(export_path)
            assert export_res.status_code == 200
            parsed = _parse_vcards(export_res.content.decode("utf-8"))
            assert sorted(c["name"] for c in parsed) == ["Alice", "New Person"]
    finally:
        await _wait_fetch_idle()
        dav.close()


@pytest.mark.asyncio
async def test_sft_local_save_does_not_clobber_carddav_cache_and_survives_carddav_backoff(monkeypatch, tmp_path):
    local = [
        {"uid": "l", "name": "Leftover Local", "emails": ["l@example.com"]},
        {"uid": "s1", "name": "Sft One Private", "emails": ["s1@example.com"], "owner": "sft_one"},
        {"uid": "b1", "name": "Admin B Private", "emails": ["b1@example.com"], "owner": "admin_b"},
    ]
    dav = _FakeCardDavServer({"a": _vcard("a", "Alice")})
    try:
        app = _make_carddav_app(monkeypatch, tmp_path, dav_url=dav.url, local_contacts=local)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert [c["name"] for c in (await client.get("/api/contacts/list", headers={"x-user": "admin"})).json()["contacts"]] == ["Alice"]

            add_res = await client.post(
                "/api/contacts/add",
                json={"name": "Sft Added", "email": "added@example.com"},
                headers={"x-user": "sft_one"},
            )
            assert add_res.status_code == 200
            assert add_res.json()["success"] is True

            assert [c["name"] for c in (await client.get("/api/contacts/list", headers={"x-user": "admin"})).json()["contacts"]] == ["Alice"]
            assert [c["name"] for c in (await client.get("/api/contacts/list", headers={"x-user": "admin_b"})).json()["contacts"]] == ["Alice"]
            assert sorted(
                c["name"] for c in (await client.get("/api/contacts/list", headers={"x-user": "sft_one"})).json()["contacts"]
            ) == ["Sft Added", "Sft One Private"]

            # Put CardDAV into failure backoff and verify sft_one still sees its own local contacts.
            dav.down = True
            _age_contact_cache(61)
            contacts_mod._fetch_contacts(force=True)
            assert [c["name"] for c in (await client.get("/api/contacts/list", headers={"x-user": "admin"})).json()["contacts"]] == ["Alice"]
            assert sorted(
                c["name"] for c in (await client.get("/api/contacts/list", headers={"x-user": "sft_one"})).json()["contacts"]
            ) == ["Sft Added", "Sft One Private"]
    finally:
        await _wait_fetch_idle()
        dav.close()
