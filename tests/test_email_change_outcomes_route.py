"""What a chat shows after a mail change, through the real chat route and both engines.

The real app runs in its own process with throwaway data. Only the model (a
local HTTP server that plays a script) and the mail server are stand-ins.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODELS = ("Ajax", "regular")

PROBE = r'''
import asyncio, json, os, sys, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

sys.modules['fastembed'] = MagicMock()
SCRIPTS, RESULTS, CALLS, REPORTS, TOLD = {}, {}, [], [], []


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['content-length'])))
        script = SCRIPTS.get(body['model'], [])
        if body['model'] in SCRIPTS:
            TOLD[:] = [str(m.get('content')) for m in body['messages'] if m.get('role') == 'tool'] or TOLD
        step = script.pop(0) if body.get('tools') and script else 'Finished.'
        if isinstance(step, str):
            delta, finish = {'content': step}, 'stop'
        else:
            delta, finish = {'tool_calls': [
                {'index': 0, 'id': 'call-' + uuid.uuid4().hex[:8], 'type': 'function',
                 'function': {'name': step[0], 'arguments': json.dumps(step[1])}}]}, 'tool_calls'
        chunks = [{'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
                  {'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish}]}]
        self.send_response(200)
        self.send_header('content-type', 'text/event-stream')
        self.end_headers()
        self.wfile.write((''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks) + 'data: [DONE]\n\n').encode())


server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
threading.Thread(target=server.serve_forever, daemon=True).start()
URL = f'http://127.0.0.1:{server.server_port}/v1/chat/completions'

import app
import routes.chat_routes as chat_routes
from httpx import ASGITransport, AsyncClient
from mcp_servers import email_server
from src.mcp_manager import McpManager
from src.settings import load_settings, save_settings
from src.tool_utils import set_mcp_manager

LISTING = """Found 2 emails:
UID: 41
From: Weekly Deals <deals@example.com>
Subject: Offers
UID: 42
From: Weekly Deals <deals@example.com>
Subject: More offers"""


class Mailbox:
    async def call_tool(self, name, arguments):
        if name in {'list_email_accounts', 'list_emails', 'search_emails', 'read_email'}:
            return SimpleNamespace(content=[SimpleNamespace(text=LISTING)], isError=False)
        CALLS.append(name)
        if name == 'draft_email':
            return SimpleNamespace(content=[SimpleNamespace(text=(
                'Created Odysseus email draft [Hello](#document-1) (document ID: 19e5690d-8bd6) from Home. '
                'It has not been sent; open the document in Odysseus to review and send.'))], isError=False)
        # One report for every call, or a list with one for each.
        report = REPORTS[0].pop(0) if isinstance(REPORTS[0], list) else REPORTS[0]
        if report is None:
            raise TimeoutError('timed out')
        return SimpleNamespace(content=[SimpleNamespace(text=report)], isError=False)


async def connect_mailbox():
    mail = McpManager()
    mail._sessions['email'] = Mailbox()
    mail._connections['email'] = {'status': 'connected', 'name': 'Email', 'transport': 'stdio'}
    mail._tools['email'] = [{'name': t.name, 'description': t.description, 'input_schema': t.inputSchema}
                            for t in await email_server.list_tools()]
    mail._resource_endpoints['email'] = ('stdio:email', 'throwaway')
    mail._register_resource_connection('email', mail._sessions['email'])
    set_mcp_manager(mail)


chat_routes._post_response_extraction_allowed = lambda **k: False
chat_routes._clear_orphaned_session_endpoint = lambda *a, **k: False


async def main():
    await connect_mailbox()
    manager, auth = app.app.state.session_manager, app.app.state.auth_manager
    async with AsyncClient(transport=ASGITransport(app=app.app), base_url='http://testserver', timeout=60) as client:
        assert auth.setup('alice', 'alice-password-1234')
        login = await client.post('/api/auth/login', json={'username': 'alice', 'password': 'alice-password-1234'})
        assert login.status_code == 200
        save_settings({**load_settings(), 'preview_full_access': True, 'agent_email_confirm': False})
        for label, message, script, report in json.loads(os.environ['PROBE_CASES']):
            for kind in ('Ajax', 'regular'):
                sid, model = 's' + uuid.uuid4().hex, kind + '-' + uuid.uuid4().hex[:8]
                manager.create_session(sid, sid, URL, model, owner='alice')
                # Each engine lists the mail tools under its own names.
                SCRIPTS[model] = [step if isinstance(step, str) or kind == 'Ajax'
                                  else [step[0].removeprefix('mcp__email__'), step[1]] for step in script]
                REPORTS[:], CALLS[:], TOLD[:] = [list(report) if isinstance(report, list) else report], [], []
                response = await client.post('/api/chat_stream', data={
                    'session': sid, 'mode': 'agent', 'use_rag': 'false', 'no_memory': 'true',
                    'no_documents': 'true', 'message': message})
                assert response.status_code == 200, response.text[-1500:]
                events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: {')]
                metrics = next((e['data'] for e in events if e.get('type') == 'metrics'), {})
                saved = (await client.get(f'/api/history/{sid}')).json()
                saved = saved.get('history', saved) if isinstance(saved, dict) else saved
                RESULTS.setdefault(label, {})[kind] = {
                    'calls': list(CALLS), 'told': list(TOLD), 'own_engine': bool(metrics.get('clean_v3_preview')),
                    'saved': [m['content'] for m in saved if m.get('role') == 'assistant'][-1],
                    'shown': [e['content'] for e in events if e.get('type') == 'final_response'][-1:]}

asyncio.run(main())
Path(os.environ['PROBE_RESULT']).write_text(json.dumps(RESULTS), encoding='utf-8')
'''

SEARCH = ["mcp__email__search_emails", {"query": "Weekly Deals"}]
BOTH = {"uids": ["41", "42"]}
CHANGES = {
    "delete": ("Delete the emails from Weekly Deals", [SEARCH], ["mcp__email__bulk_email", {"action": "delete", **BOTH}]),
    "archive": ("Archive the emails from Weekly Deals", [SEARCH], ["mcp__email__bulk_email", {"action": "archive", **BOTH}]),
    "send": ("Send an email to bob@example.com saying hello", [],
             ["mcp__email__send_email", {"to": "bob@example.com", "subject": "Hello", "body": "hello"}]),
}
SEND = CHANGES["send"][2]
DRAFT = ["mcp__email__draft_email", SEND[1]]
FALSE_CLAIMS = ("Email sent from your Home account.", "The email was sent on your behalf.", "Email sent to Bob.")
OTHER_SENDS = [[SEND[0], {**SEND[1], "body": "hello again"}], [SEND[0], {**SEND[1], "to": "me@example.com"}]]
LEFT = " 1 of the 2 requested were not in INBOX and were not changed."
OUTCOMES = {
    ("delete", "done"): ("Done — 2 email(s) moved to Trash.", "2 emails were moved to Trash."),
    ("archive", "done"): ("Done — 2 email(s) archived.", "2 emails were archived."),
    ("send", "done"): ("Sent email to ['bob@example.com'] with subject 'Hello'.", "The email to bob@example.com was sent."),
    ("delete", "partial"): ("Done — 1 email(s) moved to Trash." + LEFT,
                            "1 of 2 emails was moved to Trash. The rest was not changed."),
    ("archive", "partial"): ("Done — 1 email(s) archived." + LEFT, "1 of 2 emails was archived. The rest was not changed."),
    ("send", "partial"): ("Sent email to 1 of 2 recipients (the mail server refused eve@example.com) with subject 'Hello'.",
                          "The email was sent to 1 of 2 recipients. The mail server did not accept the others."),
    ("delete", "failed"): ("Error: No matching UIDs found in INBOX; 0 of 2 email(s) moved to Trash.",
                           "No emails were moved to Trash."),
    ("archive", "failed"): ("Error: No matching UIDs found in INBOX; 0 of 2 email(s) archived.", "No emails were archived."),
    ("send", "failed"): ("Error: The email was not sent: Connection refused", "The email to bob@example.com was not sent."),
    ("delete", "unknown"): (None, "It is not known whether the emails were moved to Trash. Check the mailbox first."),
    ("archive", "unknown"): (None, "It is not known whether the emails were archived. Check the mailbox first."),
    ("send", "unknown"): (None, "It is not known whether the email to bob@example.com was sent. Check your Sent folder "
                                "first, because sending it again could deliver it twice."),
}


QUESTIONS = ("Tell me if my reply to Boss went out.", "Please check that the delete worked.",
             "Could you check if the Weekly Deals emails were deleted?")
TRUE_ANSWER = "Yes. The reply to Boss was sent, and all three Weekly Deals emails have been deleted."
NEVER_DELETED = "All 2 emails from Weekly Deals have been deleted."
WRONG_ACCOUNT = "Error: Email account not found for selector 'bob@example.com'. Available accounts: Home"


@pytest.fixture(scope="module")
def played(tmp_path_factory):
    base = tmp_path_factory.mktemp("email-outcomes")
    data, result = base / "data", base / "result.json"
    data.mkdir()
    cases = []
    for (change, outcome), (report, _fact) in OUTCOMES.items():
        message, before, call = CHANGES[change]
        # A model that is told to go on makes the same change a second time.
        cases.append([f"{change} {outcome}", message, [*before, call, "Done.", call, "Done."], report])
    message = CHANGES["send"][0]
    cases += [
        ["draft, sent", message, [DRAFT, SEND, "Email sent to bob@example.com."], OUTCOMES["send", "done"][0]],
        ["draft, unknown", message, [DRAFT, SEND, *OTHER_SENDS, "It couldn't be sent. Shall I try again?"], None],
    ]
    wrong = [SEND[0], {**SEND[1], "account": "bob@example.com"}]
    cases.append(["wrong account, sent", message, [wrong, SEND, "Email sent to bob@example.com."],
                  [WRONG_ACCOUNT, OUTCOMES["send", "done"][0]]])
    delete = CHANGES["delete"][2]
    work = [delete[0], {**delete[1], "account": "Work"}]
    cases.append(["two accounts", CHANGES["delete"][0], [SEARCH, delete, work, "I deleted the emails."],
                  [OUTCOMES["delete", "partial"][0], OUTCOMES["delete", "done"][0]]])
    reply = ["mcp__email__reply_to_email", {"uid": "41", "body": "Thanks"}]
    for number, question in enumerate(QUESTIONS):
        # The change was made in an earlier turn. This one only looks.
        cases.append([f"question {number}", question, [SEARCH, TRUE_ANSWER, TRUE_ANSWER], None])
    cases.append(["reply", "Reply to the offers email saying thanks",
                  [SEARCH, ["mcp__email__send_email", {"to": "deals@example.com", "subject": "Re: Offers", "body": "Thanks"}],
                   reply, "I sent your reply."],
                  "Replied to UID 41: 'Re: Offers' → ['deals@example.com']"])
    missing = [delete[0], {"action": "delete", "uids": ["99"]}]
    cases += [
        ["refused delete", CHANGES["delete"][0], [SEARCH, missing, NEVER_DELETED, NEVER_DELETED], None],
        ["no delete", CHANGES["delete"][0], [SEARCH, NEVER_DELETED, NEVER_DELETED], None],
        ["refused, then right", CHANGES["delete"][0], [SEARCH, missing, delete, "I deleted the 2 emails."],
         OUTCOMES["delete", "done"][0]],
        ["wrong account, unknown", message, [wrong, SEND, "Email sent."], [WRONG_ACCOUNT, None]],
    ]
    listing = ["mcp__email__list_emails", {"max_results": 20}]
    cases += [[claim, message, [listing, DRAFT, claim, claim, claim], None] for claim in FALSE_CLAIMS]
    environment = {
        **{name: value for name, value in os.environ.items() if name != "ODYSSEUS_SPEC_ROUTER_URL"},
        "ODYSSEUS_DATA_DIR": str(data), "DATABASE_URL": "sqlite:///" + (data / "app.db").as_posix(),
        "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false", "CHROMADB_PORT": "59999",
        "PROBE_RESULT": str(result), "PROBE_CASES": json.dumps(cases),
        "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8",
    }
    run = subprocess.run([sys.executable, "-B", "-c", PROBE], env=environment, cwd=ROOT,
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    assert run.returncode == 0, run.stdout[-1500:] + run.stderr[-4000:]
    return json.loads(result.read_text(encoding="utf-8"))


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("change, outcome", OUTCOMES)
def test_the_chat_says_what_happened_to_the_mail(played, change, outcome, model):
    turn = played[f"{change} {outcome}"][model]
    fact = OUTCOMES[change, outcome][1]
    if model == "Ajax":
        # Ajax's words stay. The result follows unless everything went as Ajax says.
        assert turn["saved"] == ("Done." if outcome == "done" else f"Done.\n\n{fact}")
    else:
        assert turn["shown"] == [fact] and turn["saved"] == fact
    # Nothing asks the model to make the change again.
    assert turn["calls"] == [CHANGES[change][2][0].removeprefix("mcp__email__")]


@pytest.mark.parametrize("model", MODELS)
def test_a_draft_before_the_send(played, model):
    turn = played["draft, sent"][model]
    assert turn["saved"] == "Email sent to bob@example.com." and turn["calls"] == ["draft_email", "send_email"]


@pytest.mark.parametrize("model", MODELS)
def test_nothing_more_is_sent_after_an_unknown_send(played, model):
    turn = played["draft, unknown"][model]
    assert turn["calls"] == ["draft_email", "send_email"]
    assert turn["saved"].endswith(OUTCOMES["send", "unknown"][1])
    if model != "Ajax":
        assert "couldn't" not in turn["saved"] and "try again" not in turn["saved"]
    # The model learns why, and is not asked to correct the call and retry.
    assert "may already have arrived" in turn["told"][-1] and "Check its arguments" not in " ".join(turn["told"])


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("claim", FALSE_CLAIMS)
def test_a_false_sent_claim_gets_the_result(played, claim, model):
    turn = played[claim][model]
    assert turn["calls"] == ["draft_email"]
    fact = "A draft to bob@example.com was saved. It has not been sent."
    assert turn["saved"] == (f"{claim}\n\n{fact}" if model == "Ajax" else fact)


@pytest.mark.parametrize("model", MODELS)
def test_an_email_can_be_sent_after_a_wrong_account(played, model):
    turn = played["wrong account, sent"][model]
    assert turn["calls"] == ["send_email", "send_email"] and turn["saved"] == "Email sent to bob@example.com."


@pytest.mark.parametrize("model", MODELS)
def test_a_delete_in_two_accounts_gives_one_total(played, model):
    turn, total = played["two accounts"][model], "3 of 4 emails were moved to Trash."
    assert turn["calls"] == ["bulk_email", "bulk_email"]
    assert turn["saved"] == (f"I deleted the emails.\n\n{total}" if model == "Ajax" else total)


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("case", ["refused delete", "no delete"])
def test_a_delete_that_never_ran_is_not_claimed(played, case, model):
    turn, fact = played[case][model], "No emails were moved to Trash for this request."
    assert turn["calls"] == []
    if model == "Ajax":
        assert turn["saved"] == f"{NEVER_DELETED}\n\n{fact}"
    else:
        assert fact in turn["saved"] and NEVER_DELETED not in turn["saved"]


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("number", range(len(QUESTIONS)))
def test_a_true_answer_about_an_earlier_change_gets_no_false_line(played, number, model):
    saved = played[f"question {number}"][model]["saved"]
    assert "for this request" not in saved and "was not sent" not in saved
    if model == "Ajax":
        assert saved == TRUE_ANSWER


def test_a_reply_after_a_refused_send_is_reported_once(played):
    # Ajax may not answer an email with a new one. The other engine asks for approval here.
    turn = played["reply"]["Ajax"]
    assert turn["calls"] == ["reply_to_email"] and turn["saved"] == "I sent your reply."


@pytest.mark.parametrize("model", MODELS)
def test_a_corrected_delete_gets_no_extra_line(played, model):
    turn = played["refused, then right"][model]
    assert turn["calls"] == ["bulk_email"] and turn["saved"] == "I deleted the 2 emails."


@pytest.mark.parametrize("model", MODELS)
def test_an_unknown_second_send_is_not_called_unsent(played, model):
    turn = played["wrong account, unknown"][model]
    assert turn["saved"].endswith(OUTCOMES["send", "unknown"][1]) and "was not sent" not in turn["saved"]


def test_both_engines_were_used(played):
    for turns in played.values():
        assert [turns[model]["own_engine"] for model in MODELS] == [True, False]
