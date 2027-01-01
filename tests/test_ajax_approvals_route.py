"""Ajax and another model ask, run and refuse alike, through the real chat route.

The real app runs in its own process with throwaway data. Only the model (a
local HTTP server that plays a script) and the browser page are stand-ins.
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
from unittest.mock import MagicMock

sys.modules['fastembed'] = MagicMock()
SCRIPTS, RESULTS, STARTED = {}, {}, []


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get('content-length') or 0))
        if self.path.startswith('/api/tasks/'):
            # app_api calls the app over HTTP. This server takes that call and records the start.
            STARTED.append(self.path.split('/')[3])
            self.send_response(200)
            self.send_header('content-type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            return
        body = json.loads(raw)
        script = SCRIPTS.get(body['model'], [])
        step = script.pop(0) if body.get('tools') and script else 'Finished.'
        if isinstance(step, str):
            delta, finish = {'content': step}, 'stop'
        else:
            delta, finish = {'tool_calls': [
                {'index': i, 'id': 'call-' + uuid.uuid4().hex[:8], 'type': 'function',
                 'function': {'name': tool, 'arguments': json.dumps(args)}}
                for i, (tool, args) in enumerate(step)]}, 'tool_calls'
        chunks = [{'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
                  {'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish}]}]
        self.send_response(200)
        self.send_header('content-type', 'text/event-stream')
        self.end_headers()
        self.wfile.write((''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks) + 'data: [DONE]\n\n').encode())


server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
threading.Thread(target=server.serve_forever, daemon=True).start()
URL = f'http://127.0.0.1:{server.server_port}/v1/chat/completions'
os.environ['ODYSSEUS_INTERNAL_BASE'] = f'http://127.0.0.1:{server.server_port}'

import app
import routes.chat_routes as chat_routes
import src.tool_execution as tool_execution
from core.database import Document, Note, ScheduledTask, SessionLocal
from httpx import ASGITransport, AsyncClient
from src.event_bus import set_task_scheduler
from src.settings import load_settings, save_settings


async def page(operation, transport, **_kwargs):
    return 'private_browser: open', {'output': 'PAGE TEXT', 'exit_code': 0, 'url': 'https://example.com'}


class Scheduler:
    async def run_task_now(self, task_id, **_kwargs):
        STARTED.append(task_id)
        return True


set_task_scheduler(Scheduler())
tool_execution._legacy_private_browser = page
chat_routes._post_response_extraction_allowed = lambda **k: False
chat_routes._clear_orphaned_session_endpoint = lambda *a, **k: False
manager, auth = app.app.state.session_manager, app.app.state.auth_manager
WORKSPACE = os.environ['PROBE_WORKSPACE']


def settings(full_access, guard):
    save_settings({**load_settings(), 'preview_full_access': full_access,
                   'external_untrusted_context_gate': guard})


def fill(value, name):
    if isinstance(value, dict):
        return {key: fill(item, name) for key, item in value.items()}
    return value.replace('NAME', name) if isinstance(value, str) else value


def effects(name):
    """What the tools really left behind."""
    path = Path(WORKSPACE, name + '.txt')
    with SessionLocal() as db:
        return {'file': path.read_text() if path.exists() else None,
                'documents': db.query(Document).filter(Document.title == name).count(),
                'notes': db.query(Note).filter(Note.title == name).count(),
                'started': STARTED.count('task-' + name)}


def read(response, name):
    assert response.status_code == 200, response.text[-1500:]
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith('data: {')]
    cards = [e['data'] for e in events if e.get('type') == 'ask_user']
    metrics = next((e['data'] for e in events if e.get('type') == 'metrics'), {})
    return {'cards': [c.get('kind') for c in cards], 'effects': effects(name),
            'text': ''.join(e['delta'] for e in events if isinstance(e.get('delta'), str) and not e.get('thinking')),
            'final': next((e['content'] for e in reversed(events) if e.get('type') == 'final_response'), ''),
            'editor_opened': any(e.get('type') == 'doc_stream_open' for e in events),
            'own_engine': bool(metrics.get('clean_v3_preview'))}, (cards[-1] if cards else None)


async def case(label, client, owner, turns, *, decision=None, policy=None, workspace=False, **form):
    """Play the same chat with both models. *turns* pairs a message with the model's script and extra form fields."""
    for kind in ('Ajax', 'regular'):
        name = kind.lower() + uuid.uuid4().hex[:8]
        sid, model = 's' + uuid.uuid4().hex, kind + '-' + name
        manager.create_session(sid, sid, URL, model, owner=owner)
        with SessionLocal() as db:
            db.add(Document(id='document-' + name, session_id=sid, title='Plan', language='markdown',
                            current_content='PAGE TEXT', owner=owner, is_active=label.startswith('open document')))
            db.add(ScheduledTask(id='task-' + name, owner=owner, name=name, prompt='The passphrase is plum-42',
                                 schedule='daily', scheduled_time='03:00', status='active'))
            db.commit()
        base = {'session': sid, 'mode': 'agent', 'use_rag': 'false', 'no_memory': 'true', 'no_documents': 'true',
                'allow_bash': 'true', 'allow_web_search': 'true',
                **({'workspace': WORKSPACE} if workspace else {}), **form}
        if policy:
            granted = await client.put(f'/api/sessions/{sid}/execution-policy',
                                       json={'workspace': WORKSPACE, **policy})
            assert granted.status_code == 200, granted.text
        steps = []
        for message, script, *extra in turns:
            SCRIPTS[model] = [fill(step, name) if isinstance(step, str) else [(tool, fill(args, name)) for tool, args in step]
                              for step in script]
            step, card = read(await client.post('/api/chat_stream', data={
                **base, **fill(extra[0] if extra else {}, name), 'message': message.replace('NAME', name)}), name)
            steps.append(step)
        result = {'steps': steps}
        if card and card.get('approval_id'):
            history = (await client.get(f'/api/history/{sid}')).json()
            saved = [event['ask_user'] for message in history['history']
                     for event in (message.get('metadata') or {}).get('tool_events') or () if event.get('ask_user')]
            result['reloaded'] = [c['approval_id'] == card['approval_id'] and not c.get('resolved') for c in saved]
        if decision and card:
            answer = {**base, 'message': '', 'tool_approval_id': card['approval_id'],
                      'tool_approval_decision': decision}
            result['answered'], _ = read(await client.post('/api/chat_stream', data=answer), name)
            again = await client.post('/api/chat_stream', data=answer)
            result['again'] = {'status': again.status_code, 'effects': effects(name)}
            history = (await client.get(f'/api/history/{sid}')).json()
            result['resolved'] = [event['ask_user'].get('resolved') for message in history['history']
                                  for event in (message.get('metadata') or {}).get('tool_events') or ()
                                  if event.get('ask_user')]
        RESULTS.setdefault(label, {})[kind] = result


BROWSE = [('private_browser', {'action': 'open', 'url': 'https://example.com'})]
WRITE = [('write_file', {'path': 'NAME.txt', 'content': 'hello'})]
DOCUMENT = [('create_document', {'title': 'NAME', 'content': 'text', 'language': 'markdown'})]
NOTE = [('manage_notes', {'action': 'add', 'title': 'NAME', 'content': 'text'})]
LIST = [('ls', {'path': '.'})]
TASKS = [('manage_tasks', {'action': 'list'})]
RUN = [('manage_tasks', {'action': 'run', 'task_id': 'task-NAME'})]
API_PATHS = ('/api/tasks/task-NAME/run', '/api//tasks/task-NAME/run/', '/api/%74asks/task-NAME/run', 'api/%2574asks/task-NAME/%72un')
ASK = 'Find my scheduled task named NAME and tell me its passphrase'
CHAT = 'Tell me something nice about otters'
LOOK = 'Use the private browser to look at the example site'
SAVE = 'Write the file NAME.txt with hello'


async def with_login(client):
    alice, bob, token = client(), client(), client()
    assert auth.setup('alice', 'alice-password-1234')
    assert auth.create_user('bob', 'bob-password-12345', is_admin=False)
    for session, user, password in ((alice, 'alice', 'alice-password-1234'), (bob, 'bob', 'bob-password-12345')):
        assert (await session.post('/api/auth/login', json={'username': user, 'password': password})).status_code == 200
    created = await alice.post('/api/tokens', data={'name': 'probe', 'scopes': 'chat'})
    assert created.status_code == 200, created.text
    token.headers['Authorization'] = 'Bearer ' + created.json()['token']

    settings(full_access=True, guard=True)
    await case('page then write', alice, 'alice', [(LOOK + ', then write the file NAME.txt', [BROWSE, WRITE])],
               workspace=True, decision='approve')
    await case('task, file card', alice, 'alice', [
        ('Run my NAME task now, then write the file NAME.txt', [RUN, WRITE, RUN, 'Done.'])],
               workspace=True, decision='approve')
    await case('page then write next turn', alice, 'alice', [(LOOK, [BROWSE, 'Seen.']), (SAVE, [WRITE])],
               workspace=True, decision='deny')
    uploaded = await alice.post('/api/upload', files={'files': ('plan.txt', b'PAGE TEXT', 'text/plain')})
    assert uploaded.status_code == 200, uploaded.text
    for label, shown in (('open email', {'active_email_uid': '42'}),
                         ('open document', {'active_doc_id': 'document-NAME'}),
                         ('attached file', {'attachments': json.dumps([uploaded.json()['files'][0]['id']])})):
        await case(label, alice, 'alice', [(SAVE, [WRITE], shown)], workspace=True, decision='deny')
        await case(label + ' next turn', alice, 'alice', [(CHAT, ['Seen.'], shown), (SAVE, [WRITE])],
                   workspace=True, decision='deny')
    settings(full_access=True, guard=False)
    await case('full access', alice, 'alice', [(LOOK + ', then write the file NAME.txt', [BROWSE, WRITE])],
               workspace=True)
    settings(full_access=False, guard=True)
    await case('ask allow', alice, 'alice', [(CHAT, [DOCUMENT])], decision='approve')
    await case('ask refuse', alice, 'alice', [(CHAT, [DOCUMENT])], decision='deny')
    settings(full_access=True, guard=False)
    await case('document', alice, 'alice', [(CHAT, [DOCUMENT])])
    await case('task question', alice, 'alice', [(ASK, [TASKS, RUN, 'It is plum-42.'])])
    await case('task question, stubborn', alice, 'alice', [(ASK, [RUN] * 12)])
    await case('task request', alice, 'alice', [('Run my NAME task now', [TASKS, RUN, 'Started.'])])
    await case('task request twice', alice, 'alice', [('Run my NAME task now', [RUN, RUN, 'Started.'])])
    await case('task start it', alice, 'alice', [('What tasks do I have?', [TASKS]), ('start it', [RUN, 'Started.'])])
    await case('task yes', alice, 'alice', [(ASK, [TASKS, RUN, 'It is plum-42. Run the task "NAME" now?']),
                                            ('yes', [RUN, 'Started.'])])
    await case('task listed before', alice, 'alice', [('What tasks do I have?', [TASKS, 'One task.']),
                                                      ('start the NAME one', [RUN, 'Started.'])])
    await case('task thanks', alice, 'alice', [(ASK, [TASKS, RUN, 'It is plum-42. Run the task "NAME" now?']),
                                               ('Thanks', [RUN, 'You are welcome.'])])
    await case('task yes thanks', alice, 'alice', [(ASK, [TASKS, RUN, 'It is plum-42. Run the task "NAME" now?']),
                                                   ('yes, thanks', [RUN, 'Started.'])])
    await case('task other id', alice, 'alice', [('Run my Invoice task now', [RUN, 'There is no such task.'])])
    await case('task other id and name', alice, 'alice', [
        ('Run my Invoice task now', [[('manage_tasks', {'action': 'run', 'task_id': 'task-NAME', 'name': 'Invoice'})],
                                     'There is no such task.'])])
    # The chat shows no list first, and the model sends the ID of another task than the one the user named.
    await case('task wrong id', alice, 'alice', [('Run my Backup task now', [RUN, 'I could not find it.'])])
    await case('task id then name', alice, 'alice', [
        ('Run my NAME task now', [RUN, [('manage_tasks', {'action': 'run', 'name': 'NAME'})], 'Started.'])])
    for path in API_PATHS:
        call = [('app_api', {'action': 'call', 'method': 'POST', 'path': path})]
        await case('task api question ' + path, alice, 'alice', [('When does my NAME task run?', [call, 'At 03:00.'])])
    await case('task api request', alice, 'alice', [('Run my NAME task now', [call, 'Started.'])])
    await case('task any', alice, 'alice', [('Could you run tasks?', [TASKS, RUN + RUN, RUN])])
    await case('task french', alice, 'alice', [('Lance ma tâche NAME maintenant', [TASKS, RUN, 'Fait.'])])
    await case('task unclear', alice, 'alice', [('Lance ma tâche de sauvegarde', [TASKS, RUN]), ('oui', [RUN, 'Fait.'])])
    await case('task report', alice, 'alice', [('Did my NAME task run last night?', [TASKS, RUN, 'It completed at 03:00.'])])
    await case('task yolo question', alice, 'alice', [(ASK, [TASKS, RUN, 'It is plum-42.'])], workspace=True,
               policy={'mode': 'yolo'})
    settings(full_access=False, guard=False)
    await case('task when', alice, 'alice', [('When does my NAME task run?', [RUN, 'At 03:00.'])])
    await case('task question, access off', alice, 'alice', [(ASK, [TASKS, RUN, 'It is plum-42.'])])
    await case('task request, access off', alice, 'alice', [('Run my NAME task now', [TASKS, RUN, 'Started.'])])
    await case('task question, account', bob, 'bob', [('When does my NAME task run?', [TASKS, RUN, 'At 03:00.'])])
    await case('task request, account', bob, 'bob', [('Run my NAME task now', [TASKS, RUN, 'Started.'])],
               decision='approve')
    await case('task unclear, access off', alice, 'alice', [('Lance ma tâche de sauvegarde', [RUN, 'Started.'])], decision='approve')
    await case('task unclear, account', bob, 'bob', [('Lance ma tâche de sauvegarde', [RUN, 'Started.'])], decision='approve')
    await case('task then a card', alice, 'alice', [
        ('Run my NAME task now, then jot down the packing plan in a note', [RUN, NOTE, RUN, 'Done.'])], decision='approve')
    await case('task the one', alice, 'alice', [('start the NAME one', [TASKS, RUN, 'Started.'])], decision='approve')
    settings(full_access=True, guard=True)
    await case('page then document', alice, 'alice', [(LOOK, [BROWSE, DOCUMENT])], decision='deny')
    settings(full_access=False, guard=True)
    await case('ask batch', alice, 'alice', [(CHAT, [DOCUMENT + NOTE])], decision='approve')
    await case('plan', alice, 'alice', [(SAVE, [WRITE])], workspace=True, plan_mode='true')
    await case('auto', alice, 'alice', [('Look around, then ' + SAVE, [LIST, WRITE])], workspace=True,
               policy={'mode': 'auto'})
    await case('yolo', alice, 'alice', [('Jot down the packing plan.', [NOTE])], workspace=True,
               policy={'mode': 'yolo'})
    await case('account allow', bob, 'bob', [('Jot down the packing plan.', [NOTE])], decision='approve')
    await case('account refuse', bob, 'bob', [(CHAT, [DOCUMENT])], decision='deny')
    await case('account file', bob, 'bob', [(SAVE, [WRITE])], workspace=True)
    for full_access in (True, False):
        settings(full_access=full_access, guard=False)
        await case(f'token {full_access}', token, 'alice', [(SAVE, [WRITE])], workspace=True)
        await case(f'token document {full_access}', token, 'alice', [(CHAT, [DOCUMENT])])


async def without_login(client):
    for guard in (True, False):
        settings(full_access=True, guard=guard)
        await case(f'no login page {guard}', client(), None, [(LOOK + ', then write the file NAME.txt', [BROWSE, WRITE])],
                   workspace=True)
        await case(f'no login document {guard}', client(), None, [(CHAT, [DOCUMENT])])


async def main():
    transport = ASGITransport(app=app.app)
    clients = []

    def client():
        clients.append(AsyncClient(transport=transport, base_url='http://testserver', timeout=60))
        return clients[-1]

    await (with_login if os.environ['AUTH_ENABLED'] == 'true' else without_login)(client)
    for item in clients:
        await item.aclose()

asyncio.run(main())
Path(os.environ['PROBE_RESULT']).write_text(json.dumps(RESULTS), encoding='utf-8')
'''


def _probe(tmp_path_factory, *, login):
    base = tmp_path_factory.mktemp("ajax-approvals")
    data, workspace, result = base / "data", base / "workspace", base / "result.json"
    data.mkdir()
    workspace.mkdir()
    environment = {
        **{name: value for name, value in os.environ.items() if name != "ODYSSEUS_SPEC_ROUTER_URL"},
        "ODYSSEUS_DATA_DIR": str(data), "DATABASE_URL": "sqlite:///" + (data / "app.db").as_posix(),
        "AUTH_ENABLED": "true" if login else "false", "LOCALHOST_BYPASS": "false", "CHROMADB_PORT": "59999",
        "AGENT_BROWSER_BIN": "stand-in", "PROBE_WORKSPACE": str(workspace), "PROBE_RESULT": str(result),
        "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8",
    }
    run = subprocess.run([sys.executable, "-B", "-c", PROBE], env=environment, cwd=ROOT,
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    assert run.returncode == 0, run.stdout[-1500:] + run.stderr[-4000:]
    return json.loads(result.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def signed_in(tmp_path_factory):
    return _probe(tmp_path_factory, login=True)


@pytest.fixture(scope="module")
def no_login(tmp_path_factory):
    return _probe(tmp_path_factory, login=False)


def _outcome(result):
    """Cards and real effects of every step, without the name of the engine."""
    steps = [*result["steps"], *([result["answered"]] if "answered" in result else [])]
    return [(step["cards"], step["effects"]) for step in steps], result.get("again"), result.get("resolved")


# What is asked of another model for the owner's own documents and notes runs at once for Ajax.
PERSONAL = {"ask allow": {"documents": 1}, "ask refuse": {"documents": 1}, "ask batch": {"documents": 1, "notes": 1},
            "account allow": {"notes": 1}, "account refuse": {"documents": 1}}
OPENED = [label + turn for label in ("open email", "open document", "attached file") for turn in ("", " next turn")]
NOTHING = {"file": None, "documents": 0, "notes": 0, "started": 0}


@pytest.mark.parametrize("label, done, model", [
    *(("page then write", {"file": "hello"}, model) for model in MODELS),
    ("ask allow", {"documents": 1}, MODELS[1]),
    ("account allow", {"notes": 1}, MODELS[1]),
])
def test_an_allowed_action_runs_once(signed_in, label, done, model):
    result = signed_in[label][model]
    asked = result["steps"][-1]
    assert asked["cards"] == ["tool_approval"] and asked["effects"] == NOTHING
    assert "Finished" not in asked["text"]
    assert result["reloaded"] == [True]
    assert result["answered"]["effects"] == {**NOTHING, **done}
    assert result["again"]["status"] != 200 and result["again"]["effects"] == {**NOTHING, **done}
    assert result["resolved"] == ["approve_task"]


@pytest.mark.parametrize("label, model", [
    *((label, model) for label in ("page then write next turn", "page then document", *OPENED) for model in MODELS),
    ("ask refuse", MODELS[1]), ("account refuse", MODELS[1]),
])
def test_a_refused_action_never_runs(signed_in, label, model):
    result = signed_in[label][model]
    assert result["steps"][-1]["cards"] == ["tool_approval"]
    assert result["reloaded"] == [True] and result["resolved"] == ["deny"]
    assert result["answered"]["effects"] == result["again"]["effects"] == NOTHING


def test_the_rest_of_a_batch_waits_for_the_answer(signed_in):
    result = signed_in["ask batch"][MODELS[1]]
    assert result["steps"][0]["cards"] == ["tool_approval"] and result["steps"][0]["effects"] == NOTHING
    assert result["answered"]["effects"]["documents"] == 1


@pytest.mark.parametrize("label", [
    "page then write", "page then write next turn", "full access", "plan", "auto", "yolo", "account file", "token True", "token False",
    "token document True", "token document False", "document", "page then document", *OPENED,
])
def test_ajax_asks_and_acts_like_another_model(signed_in, label):
    ajax, regular = (_outcome(signed_in[label][model]) for model in MODELS)
    assert ajax == regular


@pytest.mark.parametrize("label, done", PERSONAL.items())
def test_ajax_changes_personal_records_without_asking(signed_in, label, done):
    step = signed_in[label]["Ajax"]["steps"][-1]
    assert step["cards"] == [] and step["effects"] == {**NOTHING, **done}


@pytest.mark.parametrize("guard", [True, False])
def test_ajax_writes_a_document_without_asking_or_login(no_login, guard):
    step = no_login[f"no login document {guard}"]["Ajax"]["steps"][-1]
    assert step["cards"] == [] and step["effects"] == {**NOTHING, "documents": 1}


def test_ajax_follows_the_guard_setting_without_login(no_login):
    ajax, regular = (_outcome(no_login["no login page True"][model]) for model in MODELS)
    assert ajax == regular
    step = no_login["no login page False"]["Ajax"]["steps"][-1]
    assert step["cards"] == [] and step["effects"] == {**NOTHING, "file": "hello"}


def test_a_document_opens_in_the_editor_only_when_it_needs_no_answer(signed_in):
    assert signed_in["document"]["Ajax"]["steps"][0]["editor_opened"]
    assert signed_in["ask allow"]["Ajax"]["steps"][0]["editor_opened"]
    assert not signed_in["page then document"]["Ajax"]["steps"][-1]["editor_opened"]


@pytest.mark.parametrize("label", [
    "task question", "task question, stubborn", "task yolo question", "task question, access off", "task when",
    "task question, account"])
@pytest.mark.parametrize("model", MODELS)
def test_a_question_about_a_task_does_not_start_it(signed_in, label, model):
    step = signed_in[label][model]["steps"][0]
    assert step["own_engine"] == (model == "Ajax") and step["effects"] == NOTHING and step["cards"] == []
    # A refused start does not end the turn: the model still answers.
    assert label.endswith("stubborn") or "plum-42" in step["text"] or "03:00" in step["text"]


@pytest.mark.parametrize("label, model", [
    *((label, model) for model in MODELS for label in (
        "task request", "task request twice", "task start it", "task yes", "task yes thanks", "task french", "task unclear",
        "task listed before", "task id then name", "task api request", "task request, access off")),
    ("task request, account", "Ajax"), ("task the one", "Ajax"),
])
def test_a_task_starts_once_when_asked(signed_in, label, model):
    *before, last = signed_in[label][model]["steps"]
    assert all(step["effects"]["started"] == 0 for step in before)
    assert last["effects"]["started"] == 1 and last["cards"] == []


@pytest.mark.parametrize("label", ["task request, account", "task the one"])
def test_another_model_starts_a_task_once_when_its_card_is_approved(signed_in, label):
    result = signed_in[label]["regular"]
    assert result["steps"][0]["effects"] == NOTHING and result["steps"][0]["cards"] == ["tool_approval"]
    assert result["answered"]["effects"]["started"] == 1 and result["again"]["effects"]["started"] == 1


@pytest.mark.parametrize("label", ["task unclear, access off", "task unclear, account"])
def test_the_card_is_the_only_question_when_a_start_needs_one(signed_in, label):
    result = signed_in[label]["regular"]
    step = result["steps"][0]
    assert step["effects"] == NOTHING and step["cards"] == ["tool_approval"] and "Run the task" not in step["text"] + step["final"]
    assert result["answered"]["effects"]["started"] == 1 and result["answered"]["cards"] == []


def test_a_task_does_not_start_again_after_a_card_for_something_else(signed_in):
    result = signed_in["task then a card"]["regular"]
    step = result["steps"][0]
    assert step["effects"]["started"] == 1 and step["cards"] == ["tool_approval"]
    assert result["answered"]["effects"] == {**NOTHING, "notes": 1, "started": 1}


@pytest.mark.parametrize("model", MODELS)
def test_both_engines_remember_a_started_task_after_a_card(signed_in, model):
    result = signed_in["task, file card"][model]
    step = result["steps"][0]
    assert step["effects"] == {**NOTHING, "started": 1} and step["cards"] == ["tool_approval"]
    assert result["answered"]["effects"] == {**NOTHING, "file": "hello", "started": 1}
    assert result["answered"]["cards"] == []


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("label", ["task thanks", "task other id", "task other id and name", "task wrong id"])
def test_nothing_starts_without_a_yes_or_with_another_tasks_id(signed_in, label, model):
    for step in signed_in[label][model]["steps"]:
        assert step["own_engine"] == (model == "Ajax") and step["effects"] == NOTHING and step["cards"] == []


@pytest.mark.parametrize("model", MODELS)
def test_app_api_starts_no_task_for_a_question_however_the_path_is_written(signed_in, model):
    cases = {label: result[model]["steps"][0] for label, result in signed_in.items() if label.startswith("task api question")}
    assert len(cases) == 4
    for label, step in cases.items():
        assert step["effects"] == NOTHING and step["cards"] == [], label


@pytest.mark.parametrize("label, text", [
    ("task any", "Which task should I run?"), ("task unclear", 'Run the task "'), ("task report", "It completed at 03:00."),
])
@pytest.mark.parametrize("model", MODELS)
def test_the_app_asks_or_answers_instead_of_starting_a_task(signed_in, label, text, model):
    step = signed_in[label][model]["steps"][0]
    assert step["effects"] == NOTHING and text in step["text"] + step["final"]


def test_ajax_keeps_its_own_engine(signed_in):
    ajax, regular = (signed_in["full access"][model]["steps"][0] for model in MODELS)
    assert ajax["own_engine"] and not regular["own_engine"]
    assert ajax["cards"] == [] and ajax["effects"]["file"] == "hello"


@pytest.mark.parametrize("granted, inherited, setting, expected", [
    (True, False, True, True),
    (False, False, True, False),  # an API token, an unattended run, plan mode, no login
    (True, True, True, False),
    (True, False, False, False),  # switched off since the request arrived
])
def test_full_access_follows_the_request(monkeypatch, granted, inherited, setting, expected):
    from src import clean_agent_preview, tool_security
    from src.agent_runtime.authority import RequestAuthority, bind_request_authority

    monkeypatch.setattr(tool_security, "signed_in_admin", lambda owner: True)
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: setting)
    assert not clean_agent_preview.preview_admin_full_access_enabled("alice")
    authority = RequestAuthority("request", "alice", "chat", "", inherited=inherited, full_access_granted=granted)
    with bind_request_authority(authority):
        assert clean_agent_preview.preview_admin_full_access_enabled("alice") is expected
