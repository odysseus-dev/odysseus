"""A model other than Ajax starts a scheduled task only when the user asked for it, through the real chat route.

This plays more chats in the app that test_ajax_approvals_route.py starts.
"""
from __future__ import annotations

import re

import pytest

from tests import test_ajax_approvals_route as route

NOTHING = {"file": None, "documents": 0, "notes": 0, "started": 0}
API_PATHS = ("/api/tasks/task-NAME/run", "/api//tasks/task-NAME/run/", "/api/%74asks/task-NAME/run",
             "api/%2574asks/task-NAME/%72un")

# Read when the app is imported.
INTERNAL_BASE = "os.environ['ODYSSEUS_INTERNAL_BASE'] = URL.split('/v1/')[0]\n"
CHATS = r'''
chat = Model.do_POST


def do_post(self):
    """app_api calls the app over HTTP. This server takes that call and records the start."""
    if not self.path.startswith('/api/tasks/'):
        return chat(self)
    self.rfile.read(int(self.headers.get('content-length') or 0))
    STARTED.append(self.path.split('/')[3])
    self.send_response(200)
    self.send_header('content-type', 'application/json')
    self.end_headers()
    self.wfile.write(b'{"ok": true}')


Model.do_POST = do_post
WHEN, NOW, UNCLEAR = 'When does my NAME task run?', 'Run my NAME task now', 'Lance ma tâche de sauvegarde'
ASKED = (ASK, [TASKS, 'It is plum-42. Run the task "NAME" now?'])


def run(**args):
    return [('manage_tasks', {'action': 'run', **args})]


async def with_login(client):
    alice, bob = client(), client()
    assert auth.setup('alice', 'alice-password-1234')
    assert auth.create_user('bob', 'bob-password-12345', is_admin=False)
    for session, user, password in ((alice, 'alice', 'alice-password-1234'), (bob, 'bob', 'bob-password-12345')):
        assert (await session.post('/api/auth/login', json={'username': user, 'password': password})).status_code == 200

    async def play(label, *turns, client=alice, owner='alice', **options):
        await case(label, client, owner, list(turns), **options)

    settings(full_access=True, guard=False)
    await play('question', (ASK, [TASKS, RUN, 'It is plum-42.']))
    await play('question, stubborn', (ASK, [RUN] * 12))
    await play('question, yolo', (ASK, [TASKS, RUN, 'It is plum-42.']), workspace=True, policy={'mode': 'yolo'})
    await play('question about the last run', ('Did my NAME task run last night?', [TASKS, RUN, 'It completed at 03:00.']))
    await play('request', (NOW, [TASKS, RUN, 'Started.']))
    await play('request, model repeats', (NOW, [RUN, RUN, run(name='NAME'), 'Started.']))
    await play('request in French', ('Lance ma tâche NAME maintenant', [TASKS, RUN, 'Fait.']))
    await play('start it', ('What tasks do I have?', [TASKS]), ('start it', [RUN, 'Started.']))
    await play('part of the name', ('What tasks do I have?', [TASKS, 'One task.']), ('start the NAME one', [RUN, 'Started.']))
    await play('yes', ASKED, ('yes', [RUN, 'Started.']))
    await play('yes, thanks', ASKED, ('yes, thanks', [RUN, 'Started.']))
    await play('thanks', ASKED, ('Thanks', [RUN, 'You are welcome.']))
    await play('unclear, then yes', (UNCLEAR, [TASKS, RUN]), ('oui', [RUN, 'Fait.']))
    await play('no task named', ('Could you run tasks?', [TASKS, RUN + RUN, RUN]))
    # The chat shows no list first, and the model sends the ID of another task than the one the user named.
    await play('wrong id', ('Run my Backup task now', [RUN, 'I could not find it.']))
    await play('wrong id, right name', ('Run my Backup task now', [run(task_id='task-NAME', name='Backup'), 'I could not find it.']))
    for path in API_PATHS:
        call = [('app_api', {'action': 'call', 'method': 'POST', 'path': path})]
        await play('app_api question ' + path, (WHEN, [call, 'At 03:00.']))
    await play('app_api request', (NOW, [call, 'Started.']))
    settings(full_access=True, guard=True)
    await play('file card', (NOW + ', then write the file NAME.txt', [RUN, WRITE, RUN, 'Done.']), workspace=True, decision='approve')
    settings(full_access=False, guard=False)
    await play('question, access off', (WHEN, [RUN, 'At 03:00.']))
    await play('request, access off', (NOW, [TASKS, RUN, 'Started.']))
    await play('unclear, access off', (UNCLEAR, [RUN, 'Started.']), decision='approve')
    await play('note card', (NOW + ', then jot down the packing plan in a note', [RUN, NOTE, RUN, 'Done.']), decision='approve')
    user = {'client': bob, 'owner': 'bob'}
    await play('question, account', (WHEN, [TASKS, RUN, 'At 03:00.']), **user)
    await play('request, account', (NOW, [TASKS, RUN, 'Started.']), decision='approve', **user)
    await play('unclear, account', (UNCLEAR, [RUN, 'Started.']), decision='approve', **user)


'''


def _program(probe):
    """The program of the other test file with the chats of this one."""
    start, app, main = re.split(r"^(?=import app$|async def main\(\):$)", probe, flags=re.M)
    return f"{start}{INTERNAL_BASE}{app}API_PATHS = {API_PATHS!r}\n{CHATS}{main}"


@pytest.fixture(scope="module")
def chats(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(route, "PROBE", _program(route.PROBE))
        return route._probe(tmp_path_factory, login=True)


def _steps(chats, label):
    steps = chats[label]["regular"]["steps"]
    assert not any(step["own_engine"] for step in steps)
    return steps


@pytest.mark.parametrize("label", [
    "question", "question, stubborn", "question, yolo", "question about the last run", "question, access off",
    "question, account"])
def test_a_question_about_a_task_does_not_start_it(chats, label):
    [step] = _steps(chats, label)
    assert step["effects"] == NOTHING and step["cards"] == []
    # A refused start does not end the turn: the model still answers.
    assert label.endswith("stubborn") or "plum-42" in step["text"] or "03:00" in step["text"]


@pytest.mark.parametrize("label", [
    "request", "request, model repeats", "request in French", "start it", "part of the name", "yes", "yes, thanks",
    "unclear, then yes", "app_api request", "request, access off"])
def test_a_task_starts_once_when_asked(chats, label):
    *before, last = _steps(chats, label)
    assert all(step["effects"]["started"] == 0 for step in before)
    assert last["effects"]["started"] == 1 and last["cards"] == []


@pytest.mark.parametrize("label", ["thanks", "wrong id", "wrong id, right name"])
def test_nothing_starts_without_a_yes_or_with_another_tasks_id(chats, label):
    for step in _steps(chats, label):
        assert step["effects"] == NOTHING and step["cards"] == []


@pytest.mark.parametrize("path", API_PATHS)
def test_app_api_starts_no_task_for_a_question_however_the_path_is_written(chats, path):
    [step] = _steps(chats, "app_api question " + path)
    assert step["effects"] == NOTHING and step["cards"] == []


@pytest.mark.parametrize("label, text", [("no task named", "Which task should I run?"), ("unclear, then yes", 'Run the task "')])
def test_the_app_asks_when_the_request_is_not_clear(chats, label, text):
    step = _steps(chats, label)[0]
    assert step["effects"] == NOTHING and text in step["final"]


@pytest.mark.parametrize("label", ["request, account", "unclear, access off", "unclear, account"])
def test_the_card_is_the_only_question_when_a_start_needs_one(chats, label):
    [step] = _steps(chats, label)
    answered = chats[label]["regular"]["answered"]
    assert step["effects"] == NOTHING and step["cards"] == ["tool_approval"]
    assert "Run the task" not in step["text"] + step["final"]
    assert answered["effects"]["started"] == 1 and answered["cards"] == []


@pytest.mark.parametrize("label, done", [("file card", {"file": "hello"}), ("note card", {"notes": 1})])
def test_a_started_task_is_remembered_after_a_card_for_something_else(chats, label, done):
    [step] = _steps(chats, label)
    answered = chats[label]["regular"]["answered"]
    assert step["effects"] == {**NOTHING, "started": 1} and step["cards"] == ["tool_approval"]
    assert answered["effects"] == {**NOTHING, **done, "started": 1} and answered["cards"] == []


@pytest.mark.parametrize("label", ["question", "question, access off", "question, account", "app_api question " + API_PATHS[0]])
def test_ajax_does_not_use_this_check(chats, label):
    [step] = chats[label]["Ajax"]["steps"]
    assert step["own_engine"] and step["effects"]["started"] == 1 and step["cards"] == []
