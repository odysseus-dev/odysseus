"""The Reply button reuses a draft only for the same email, and the draft keeps the email's account."""
import json
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import core.database as cdb
import routes.document_routes as document_routes
from core.database import Document, EmailAccount
from core.database import Session as ChatSession
from routes.document_helpers import DocumentCreate
from routes.email import email_routes
from tests.helpers.js_modules import js_function_source
from tests.helpers.sqlite_db import make_temp_sqlite

ROOT = Path(__file__).resolve().parents[1]
ANNA, CARLA = "<anna@example.com>", "<carla@example.com>"


@pytest.fixture
def app(monkeypatch):
    """Both accounts hold an email with UID 5: Anna's in Home (the default), Carla's in Work."""
    sessions, engine, tmpfile = make_temp_sqlite(cdb.Base.metadata)
    tmpfile.close()
    monkeypatch.setattr(cdb, "SessionLocal", sessions)
    monkeypatch.setattr(document_routes, "SessionLocal", sessions)
    monkeypatch.setattr(email_routes, "_start_poller", lambda: None)
    with sessions() as db:
        db.add(ChatSession(id="chat", owner="alice", name="Chat", endpoint_url="", model=""))
        for account, owner, default in (("home", "alice", True), ("work", "alice", False), ("bobs", "bob", True)):
            db.add(EmailAccount(id=account, owner=owner, name=account, is_default=default))
        db.commit()
    yield sessions
    engine.dispose()
    Path(tmpfile.name).unlink(missing_ok=True)


def endpoint(router, path, method):
    return next(r.endpoint for r in router.routes if r.path == path and method in r.methods)


def content(message_id, body="Hi"):
    return f"To: x@example.com\nSubject: Re: Lunch\nIn-Reply-To: {message_id}\nX-Source-UID: 5\nX-Source-Folder: INBOX\n---\n{body}"


def add_draft(sessions, draft_id, account, message_id, minutes=0):
    with sessions() as db:
        stamp = datetime(2026, 12, 14, 10) + timedelta(minutes=minutes)
        db.add(Document(id=draft_id, title="Re: Lunch", language="email", version_count=1, is_active=True,
                        owner="alice", session_id="chat", source_email_account_id=account,
                        current_content=content(message_id), created_at=stamp, updated_at=stamp))
        db.commit()


async def find(account, message_id):
    found = endpoint(email_routes.setup_email_routes(), "/api/email/reply-draft", "GET")
    return (await found(uid="5", folder="INBOX", message_id=message_id, account_id=account, owner="alice"))["doc_id"]


async def create(**fields):
    request = SimpleNamespace(state=SimpleNamespace(current_user="alice"), app=SimpleNamespace(state=SimpleNamespace(
        auth_manager=SimpleNamespace(get_privileges=lambda user: {"can_use_documents": True}))))
    made = endpoint(document_routes.setup_document_routes(MagicMock()), "/api/document", "POST")
    return await made(request=request, req=DocumentCreate(session_id="chat", title="Re: Lunch", language="email", **fields))


@pytest.mark.parametrize("account,message_id,draft", [("home", ANNA, "to-anna"), ("work", CARLA, "to-carla"), ("", ANNA, "to-anna")])
async def test_each_account_finds_its_own_draft(app, account, message_id, draft):
    add_draft(app, "to-anna", "home", ANNA)
    add_draft(app, "to-carla", "work", CARLA, minutes=5)
    assert await find(account, message_id) == draft


@pytest.mark.parametrize("stored", ["home", None])
async def test_a_draft_for_the_other_accounts_email_is_not_found(app, stored):
    add_draft(app, "to-anna", stored, ANNA)
    assert await find("work", CARLA) is None


async def test_a_draft_without_an_account_is_found_by_its_message(app):
    add_draft(app, "to-carla", None, CARLA)
    assert await find("work", CARLA) == "to-carla"


async def test_the_same_message_in_both_accounts_keeps_two_drafts(app):
    add_draft(app, "to-anna", "home", ANNA)
    assert await find("work", ANNA) is None


@pytest.mark.parametrize("given,stored", [("work", "work"), ("", "home"), ("bobs", None), ("removed", None), (None, None)])
async def test_a_new_draft_stores_an_account_its_owner_can_use(app, given, stored):
    made = await create(content=content(CARLA), source_email_account_id=given)
    assert made["source_email_account_id"] == stored


@pytest.mark.parametrize("stored", ["home", None])
async def test_creating_a_draft_never_overwrites_the_other_accounts_draft(app, stored):
    add_draft(app, "to-anna", stored, ANNA)
    made = await create(content=content(CARLA, "For Carla"), source_email_account_id="work")
    assert made["id"] != "to-anna"
    with app() as db:
        assert db.get(Document, "to-anna").current_content == content(ANNA)


async def test_creating_a_second_draft_for_the_same_email_updates_the_first(app):
    first = await create(content=content(CARLA), source_email_account_id="work")
    second = await create(content=content(CARLA, "Changed"), source_email_account_id="work")
    assert second["id"] == first["id"] and "Changed" in second["current_content"]


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
@pytest.mark.parametrize("email_account,used", [("work", "work"), (None, "home")])
def test_reply_passes_the_emails_own_account_even_if_the_list_shows_another(email_account, used):
    """The list shows Home. An email open in a tab can still be in Work."""
    source = (ROOT / "static/js/emailInbox.js").read_text(encoding="utf-8")
    harness = f"""
const API_BASE = '', _replySeparator = '--', seen = {{}};
const window = {{ __odysseusActiveEmailAccount: 'home', innerWidth: 1200 }};
const requestAnimationFrame = run => run();
let _currentFolder = 'INBOX', _openEmailRequestSeq = 0;
const sessionModule = {{ getCurrentSessionId: () => 'chat' }};
const _isMyEmailAddress = () => false, _withoutMyAddresses = () => [];
const _bringEmailReplyDraftToFrontOnMobile = () => {{}}, _focusMobileReplyBody = () => {{}};
const _docModule = {{ isPanelOpen: () => true, injectFreshDoc() {{}},
  findEmailDocId: (...args) => {{ seen.editor = args; return null; }} }};
async function fetch(url, options) {{
  if (url.startsWith('/api/email/reply-draft')) {{
    seen.server = new URLSearchParams(url.split('?')[1]).get('account_id');
    return {{ ok: true, json: async () => ({{ doc_id: null }}) }};
  }}
  seen.created = JSON.parse(options.body).source_email_account_id;
  return {{ ok: true, status: 200, json: async () => ({{ id: 'new' }}) }};
}}
{js_function_source("_findServerReplyDraftDocId", source)}
{js_function_source("_openEmail", source)}
const email = {{ uid: '5', account_id: {json.dumps(email_account)} }};
await _openEmail(email, null, {{ from_address: 'carla@example.com', subject: 'Lunch', body: 'Hi', message_id: '<m>' }});
console.log(JSON.stringify(seen));
"""
    run = subprocess.run(["node", "--input-type=module"], input=harness, capture_output=True, text=True,
                         encoding="utf-8", cwd=ROOT, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {"editor": ["5", "INBOX", used, "<m>"], "server": used, "created": used}


@pytest.mark.skipif(not shutil.which("node"), reason="node binary not on PATH")
@pytest.mark.parametrize("listed,overwritten", [("home", ["to-anna"]), ("work", [])])
def test_a_reply_written_by_the_chat_leaves_the_other_accounts_draft_alone(listed, overwritten):
    source = (ROOT / "static/js/chatStream.js").read_text(encoding="utf-8")
    # A dynamic import can't be resolved from stdin; only whether it is reached matters.
    handler = js_function_source("handleUIControl", source).replace("import(", "load(")
    harness = f"""
const written = [], looked = [], uiModule = {{ esc: String, showToast() {{}} }};
const window = {{ __odysseusActiveEmailAccount: {json.dumps(listed)} }};
const load = () => new Promise(() => {{}});
const documentModule = {{
  getActiveEmailComposerContext: () => ({{ docId: 'to-anna', sourceAccountId: 'home', sourceUid: '5', sourceFolder: 'INBOX' }}),
  findEmailDocId: (...args) => {{ looked.push(args); return null; }},
  replaceEmailReplyBody: id => written.push(id),
}};
{handler}
handleUIControl({{ ui_event: 'open_email_reply', uid: '5', folder: 'INBOX', body: 'See you there' }});
console.log(JSON.stringify({{ written, looked }}));
"""
    run = subprocess.run(["node", "--input-type=module"], input=harness, capture_output=True, text=True,
                         encoding="utf-8", cwd=ROOT, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {"written": overwritten, "looked": [] if overwritten else [["5", "INBOX", "work"]]}
