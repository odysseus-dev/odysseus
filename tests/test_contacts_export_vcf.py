import json
import threading
from datetime import datetime, timedelta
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
    stale_time = datetime.utcnow() - timedelta(minutes=5)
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
