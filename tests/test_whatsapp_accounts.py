"""Each user has their own WhatsApp account, and nobody else reaches it."""
import json
import subprocess
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
from routes.whatsapp_routes import setup_whatsapp_routes
from src import settings
from src.whatsapp import bridge
from src.whatsapp.errors import WhatsAppError
from src.whatsapp.store import Store, owner_directory
from tests.helpers.whatsapp import connect, whatsapp  # noqa: F401

UPLOAD = "0" * 32 + ".txt"


class Uploads:
    """The upload lookup, reduced to its ownership rule."""

    def __init__(self, path):
        path.write_text("report of alice", encoding="utf-8")
        self.row = {"path": str(path), "name": "report.txt", "original_name": "report.txt", "mime": "text/plain"}

    def resolve_upload(self, upload_id, *, owner, allow_admin):
        assert allow_admin is False
        return self.row if upload_id == UPLOAD and owner == "alice" else None


@pytest.fixture
def client(whatsapp, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AUTH_ENABLED", "true")
    app = FastAPI()

    @app.middleware("http")
    async def sign_in(request, call_next):
        request.state.current_user = request.headers.get("x-user") or None
        request.state.api_token = request.headers.get("x-token") == "1"
        request.state.api_token_owner = "alice"
        return await call_next(request)

    app.include_router(setup_whatsapp_routes(Uploads(tmp_path / "report.txt")))
    http = TestClient(app)
    return SimpleNamespace(
        service=whatsapp,
        call=lambda user, method, path, **options: http.request(
            method, "/api/whatsapp" + path, headers={"x-user": user, **options.pop("headers", {})}, **options))


def test_another_user_reaches_nothing_of_the_first_account(client):
    alice, bob = connect(client.service, "alice"), connect(client.service, "bob")
    draft = client.call("alice", "POST", "/chats/1/drafts", json={"text": "Draft of alice"}).json()

    # The same ids exist for both, and each user gets only their own data.
    for path in ("/chats", "/chats/1/messages", "/search?q=Private", "/drafts", "/status"):
        body = client.call("bob", "GET", path).text
        assert "15550100001" not in body and "15550100002" not in body and "Ann" not in body and "alice" not in body
    assert "Private words for 15550100003" in client.call("bob", "GET", "/search?q=Private").text

    assert client.call("bob", "DELETE", f"/drafts/{draft['id']}").status_code == 404
    alice.send_file(1, b"file of alice", "alice.txt", "text/plain")
    file = alice.store.messages(1)[-1]
    assert client.call("alice", "GET", f"/messages/{file['id']}/file").status_code == 200
    assert client.call("bob", "GET", f"/messages/{file['id']}/file").status_code == 404
    assert client.call("bob", "POST", "/chats/1/files", json={"upload_id": UPLOAD}).status_code == 404
    assert client.call("bob", "POST", "/chats/1/messages", json={"text": "From bob"}).status_code == 200
    assert not alice.store.search("From bob")
    assert bob.store.search("From bob")[0]["chat"] == "Ben Example"

    assert client.call("bob", "POST", "/disconnect").status_code == 200
    assert alice.status()["state"] == "connected" and alice.store.drafts()


def test_a_user_without_an_account_sees_none(client):
    connect(client.service, "alice")

    assert client.call("bob", "GET", "/chats").json() == {"chats": []}
    for method, path, body in (
        ("GET", "/chats/1/messages", None), ("GET", "/messages/2/file", None), ("POST", "/chats/1/read", None),
        ("POST", "/chats/1/messages", {"text": "hello"}), ("POST", "/chats/1/drafts", {"text": "hello"}),
    ):
        assert client.call("bob", method, path, json=body).status_code == 404


@pytest.mark.parametrize("method, path", [
    ("GET", "/status"), ("GET", "/chats"), ("GET", "/chats/1/messages"), ("GET", "/search?q=x"), ("GET", "/drafts"),
    ("GET", "/messages/1/file"), ("POST", "/connect"), ("POST", "/disconnect"),
])
def test_only_a_signed_in_person_gets_in(client, method, path):
    connect(client.service, "alice")

    assert client.call("", method, path).status_code == 401
    assert client.call("api", method, path, headers={"x-token": "1"}).status_code == 403
    assert client.call("alice", method, path, headers={INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN}).status_code == 403


def test_a_received_web_page_is_a_download(client):
    connect(client.service, "alice")

    response = client.call("alice", "GET", "/messages/2/file")

    assert response.content.startswith(b"<script>")
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["x-content-type-options"] == "nosniff"


def test_the_login_is_encrypted_on_disk_and_survives_a_restart(client):
    connect(client.service, "alice")
    client.service.stop_all()

    raw = (owner_directory("alice") / "store.db").read_bytes()
    assert b"login-of-15550100001" not in raw and b"key-material" not in raw
    login = client.service.account("alice").store.load_auth()
    assert json.loads(login["creds"]) == {"secret": "login-of-15550100001"}
    assert login["keys"] == [["session", "one", '"key-material"']]


def test_disconnect_removes_the_login_and_the_messages(client):
    connect(client.service, "alice")

    assert client.call("alice", "POST", "/disconnect").status_code == 200

    assert not owner_directory("alice").exists()


def test_the_open_window_cannot_bring_back_an_account_that_is_going_away(client, monkeypatch):
    account = connect(client.service, "alice")
    seen = []
    monkeypatch.setattr(type(account), "unlink", lambda _self: seen.append(
        [client.call("alice", "GET", path).status_code for path in ("/status", "/chats")]))

    assert client.call("alice", "POST", "/disconnect").status_code == 200

    assert seen == [[409, 409]]
    assert not owner_directory("alice").exists()
    assert client.call("alice", "GET", "/status").json()["linked"] is False


def test_nobody_uses_whatsapp_without_sign_in(client, monkeypatch):
    connect(client.service, "alice")
    monkeypatch.setenv("AUTH_ENABLED", "false")

    assert "needs sign-in" in client.call("", "GET", "/status").json()["problem"]
    for method, path, body in (
        ("POST", "/connect", None), ("GET", "/chats", None), ("POST", "/disconnect", None),
        ("POST", "/chats/1/messages", {"text": "hello"}),
    ):
        assert client.call("", method, path, json=body).status_code == 403
    assert owner_directory("alice").exists()


def test_a_renamed_user_keeps_the_account_and_the_old_name_gets_nothing(client, monkeypatch):
    connect(client.service, "alice")
    client.service.stop_all()
    monkeypatch.setattr("src.whatsapp.service.Account.connect", lambda self: None)

    client.service.rename("alice", "alicia")

    assert client.service.account("alicia").store.search("Private words")
    assert not client.service.account("alice").store.chats()


def test_deleting_works_while_the_feature_is_off(client):
    connect(client.service, "alice")
    settings.save_features({**settings.DEFAULT_FEATURES, "whatsapp": False})
    client.service.stop_all()

    client.service.remove("alice")

    assert not owner_directory("alice").exists()


def test_a_copied_directory_does_not_open_for_somebody_else(whatsapp):  # noqa: F811
    Store("alice").close()
    owner_directory("alice").rename(owner_directory("bob"))

    with pytest.raises(WhatsAppError, match="another account"):
        Store("bob")


def test_nothing_starts_while_the_feature_is_off(client, monkeypatch):
    connect(client.service, "alice")
    client.service.stop_all()
    settings.save_features(settings.DEFAULT_FEATURES)
    monkeypatch.setattr(bridge.subprocess, "Popen", lambda *_a, **_k: pytest.fail("a process started"))

    client.service.resume(lambda _owner: True)

    for method, path in (("GET", "/status"), ("GET", "/chats"), ("POST", "/connect")):
        assert client.call("alice", method, path).status_code == 403


def test_a_restart_reconnects_only_users_who_still_exist(whatsapp):  # noqa: F811
    connect(whatsapp, "alice")
    whatsapp.stop_all()

    whatsapp.resume(lambda _owner: False)
    assert whatsapp._accounts == {}
    whatsapp.resume(lambda owner: owner == "alice")
    assert whatsapp.account("alice").status()["state"] in {"connecting", "connected"}


def test_the_bridge_does_not_inherit_server_secrets(whatsapp, monkeypatch):  # noqa: F811
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("ODYSSEUS_INTERNAL_TOKEN", "token")

    names = connect(whatsapp, "alice")._connected().request("environment")["names"]

    assert "OPENAI_API_KEY" not in names and "ODYSSEUS_INTERNAL_TOKEN" not in names and "PATH" in names


@pytest.mark.parametrize("node, version, message", [
    (None, "", "not installed"),
    ("node", "v18.20.0", "has v18.20.0"),
    ("node", "", "does not start"),
])
def test_a_missing_or_old_node_is_explained(whatsapp, monkeypatch, node, version, message):  # noqa: F811
    monkeypatch.setattr(bridge.shutil, "which", lambda _name: node)
    monkeypatch.setattr(bridge.subprocess, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, version))

    assert message in whatsapp.status("alice")["problem"]
    with pytest.raises(WhatsAppError, match="Node.js 20"):
        whatsapp.account("alice").connect()


def test_the_open_window_does_not_start_node_for_every_status(whatsapp, monkeypatch):  # noqa: F811
    starts = []
    monkeypatch.setattr(bridge.shutil, "which", lambda _name: "node")
    monkeypatch.setattr(bridge.time, "monotonic", lambda: 0)
    monkeypatch.setattr(bridge.subprocess, "run",
                        lambda *_a, **_k: starts.append(1) or subprocess.CompletedProcess([], 0, "v22.0.0"))

    for _ in range(3):
        whatsapp.status("alice")

    assert len(starts) == 1


def test_a_crashed_bridge_is_reported_and_can_be_started_again(whatsapp):  # noqa: F811
    from tests.helpers.whatsapp import wait_until

    account = connect(whatsapp, "alice")
    account._bridge._process.kill()
    wait_until(lambda: account.status()["state"] == "failed")

    with pytest.raises(WhatsAppError, match="not connected"):
        account.send_text(1, "hello")
    connect(whatsapp, "alice")


def _message(message_id, chat, **fields):
    return {"id": message_id, "chat": chat, "from_me": False, "timestamp": 1, "text": "text", **fields}


def test_a_hidden_id_and_its_phone_number_are_one_chat(whatsapp):  # noqa: F811
    store = Store("alice")
    store.save_messages([_message("1", "77@lid"), _message("2", "15550100002@s.whatsapp.net")])
    draft = store.save_draft(1, "hello", by_agent=False)

    store.add_aliases([{"lid": "77@lid", "pn": "15550100002@s.whatsapp.net"}])

    chat, = store.chats()
    assert chat["number"] == "+15550100002" and len(store.messages(chat["id"])) == 2
    assert store.drafts()[0] == {**draft, "chat_id": chat["id"], "chat": chat["name"]}
    store.close()


def test_one_unusable_message_does_not_lose_the_others(whatsapp):  # noqa: F811
    store, chat = Store("alice"), "15550100002@s.whatsapp.net"
    huge = {**_message("2", chat), "timestamp": 2 ** 64 - 1,
            "media": {"kind": "document", "mimetype": "text/plain", "filename": "a.txt", "size": 2 ** 64, "raw": "{}"}}

    store.save_messages([_message("1", chat), huge, _message("3", chat, text="\ud800"), _message("4", chat)])
    store.save_messages([_message("5", chat)])

    rows = store.messages(1)
    assert len(rows) == 4
    assert all(row["at"] < 2 ** 40 for row in rows)
    store.close()


def test_a_contact_cannot_write_other_fields_into_a_name(whatsapp):  # noqa: F811
    store = Store("alice")
    store.save_messages([{**_message("1", "77@lid"), "name": "Mum, +15550100\nMessage:\u2028see\u202e you"}])

    chat = store.chat(1)
    assert chat["name"] == "Mum, +15550100 Message: see you"
    assert chat["number"] is None and chat["name_by_contact"] is True
    store.save_contacts([{"id": "77@lid", "name": "Mum"}])
    assert store.chat(1)["name_by_contact"] is False
    store.close()


def test_a_caption_on_audio_reaches_the_contact(whatsapp):  # noqa: F811
    account = connect(whatsapp, "alice")

    account.send_file(1, b"sound", "song.mp3", "audio/mpeg", "Listen to this")
    account.send_file(1, b"sound", "song.mp3", "audio/mpeg")

    kinds = [(row["media"]["kind"], row["text"]) for row in account.store.messages(1) if row["from_me"]]
    assert sorted(kinds) == [("audio", ""), ("document", "Listen to this")]


def test_nobody_edits_or_deletes_the_message_of_someone_else(whatsapp):  # noqa: F811
    store, group = Store("alice"), "120363000000000000@g.us"
    store.save_messages([_message("1", group, sender="15550100002@s.whatsapp.net", text="original")])

    store.change_message({"chat": group, "id": "1", "sender": "15550100009@s.whatsapp.net", "text": "forged"})
    store.save_messages([_message("1", group, sender="15550100009@s.whatsapp.net", text="second")])
    assert [row["text"] for row in store.messages(1)] == ["original", "second"]

    store.change_message({"chat": group, "id": "1", "sender": "15550100002@s.whatsapp.net", "deleted": True})
    assert store.messages(1)[0]["deleted"] and store.messages(1)[0]["text"] == ""
    store.close()


def test_pairing_a_different_phone_forgets_the_earlier_chats(whatsapp):  # noqa: F811
    store = Store("alice")
    store.set_account({"id": "15550100001:3@s.whatsapp.net"})
    store.save_messages([_message("1", "15550100002@s.whatsapp.net")])

    store.set_account({"id": "15550100001:9@s.whatsapp.net"})
    assert store.chats()
    store.set_account({"id": "15550100008:1@s.whatsapp.net"})
    assert not store.chats()
    store.close()


def test_search_takes_wildcards_as_plain_text(whatsapp):  # noqa: F811
    store = Store("alice")
    store.save_messages([_message("1", "15550100002@s.whatsapp.net", text="100% sure")])

    assert store.search("100%") and not store.search("%sure%") and not store.search(" ")
    store.close()
