"""Authenticated application probe for the isolated, synthetic mailbox-free guest.

The sealed application process configures the launcher-delivered control
channel, then runs the real ASGI lifespan (authentication of the supervisor
delivery, status reconciliation of the private effect store, installation of
the protected workspace) and real authenticated HTTP chat turns. Only the
model provider is scripted. The model's ``apply_patch`` call reaches the
workspace solely through Gate08 and the broker.
"""
import json
import os
import sys
from unittest.mock import MagicMock

OWNER, PASSWORD, SESSION = 'synthetic-owner', 'guest-fixture-password', 'sec01-guest-turn'
CRASH_AFTER_COMMIT = 75


def _tool_call(call_id, name, arguments):
    return 'data: ' + json.dumps({'type': 'tool_calls', 'calls': [
        {'id': call_id, 'name': name, 'arguments': json.dumps(arguments)}]}) + '\n\n'


def _answer(text):
    return ['data: ' + json.dumps({'delta': text}) + '\n\n', 'data: [DONE]\n\n']


def _patch(old_line, new_line):
    return (f"*** Begin Patch\n*** Update File: draft.txt\n@@\n-{old_line}\n+{new_line}\n"
            "*** End Patch")


def _patch_settlements(directory):
    from pathlib import Path
    from src.agent_runtime.effect_log import EffectLog

    settled, pending = [], 0
    for path in sorted(Path(directory).glob('*.jsonl')):
        log = EffectLog.load(path.stem, directory=directory)
        pending += len(log.pending_patches())
        history = log.history()
        for claim in history.claims:
            outcome = history.latest_outcome(claim.effect_id)
            if claim.operation.tool == 'apply_patch' and outcome is not None:
                settled.append(outcome.broker_settlement)
    return settled, pending


def _assert_crash_recovered(directory):
    """The crashed provision patch is settled from broker status, not resubmitted."""
    settled, pending = _patch_settlements(directory)
    assert pending == 0, pending
    assert len(settled) == 1 and settled[0] is not None, settled
    assert settled[0].kind == 'verified_commit' and settled[0].post_state[0][:2] == ('draft.txt', True), settled
    print("HV2_GUEST_EFFECT_RECOVERY_OK", flush=True)


async def authenticated_turn(recover, *, launch, workspace):
    """Provision: chat, then a patch turn that crashes after the broker commit.

    Restart: the lifespan recovers that commit by status; chat history
    survives; a second patch turn commits and settles in the same process.
    """
    # The offline engineering environment has no embedding model.
    sys.modules['fastembed'] = MagicMock()
    from src.workspace_broker import runtime
    runtime.configure_protected_workspace(launch)

    from httpx import ASGITransport, AsyncClient
    import app
    import routes.chat_routes as routes
    from src import llm_core

    manager = app.app.state.session_manager
    auth = app.app.state.auth_manager
    answer = 'Restart verified.' if recover else 'Provision verified.'
    if not recover:
        assert auth.setup(OWNER, PASSWORD)
        manager.create_session(SESSION, 'Guest', 'http://fixture.invalid', 'fixture-model',
                               owner=OWNER, cwd=workspace)
        if launch.scope.project_id is not None:
            from core.database import SessionLocal
            from src.agent_runtime.project_authority import bind_session_project, create_project

            with SessionLocal() as db:
                raw = db.connection().connection
                create_project(raw, launch.scope.project_id, OWNER, "Guest project")
                bind_session_project(raw, SESSION, launch.scope.project_id, OWNER)
                db.commit()

    rounds = []
    script = []

    async def provider(**kwargs):
        rounds.append(kwargs)
        for frame in script.pop(0):
            yield frame

    llm_core.stream_llm = provider
    routes._clear_orphaned_session_endpoint = lambda *a, **k: False
    routes._post_response_extraction_allowed = lambda **kwargs: False

    async def post(client, message):
        response = await client.post('/api/chat_stream', data={
            'message': message, 'session': SESSION, 'mode': 'agent', 'compare_mode': 'false',
            'use_rag': 'false', 'no_memory': 'true', 'no_documents': 'true',
        })
        assert response.status_code == 200, response.text[-1500:]
        return response.text

    async with app.app.router.lifespan_context(app.app):
        mount = runtime.protected_workspace(workspace)
        assert mount is not None and mount.available
        print("HV2_GUEST_ROLE_DELIVERY_OK", flush=True)
        if recover:
            _assert_crash_recovered(mount.effects_dir)
        transport = ASGITransport(app=app.app)
        async with AsyncClient(transport=transport, base_url='http://guest.invalid') as client:
            assert (await client.get('/api/sessions')).status_code == 401
            login = await client.post('/api/auth/login', json={'username': OWNER, 'password': PASSWORD})
            assert login.status_code == 200 and 'odysseus_session' in client.cookies
            script.append(_answer(answer))
            text = await post(client, 'Hello again' if recover else 'Hello')
            assert answer in text, text[-1500:]
            if recover:
                assert any(m.get('content') == 'Provision verified.' for m in rounds[0]['messages'])
            print("HV2_GUEST_AUTHENTICATED_TURN_OK", flush=True)

            old_line, new_line = ('new', 'newer') if recover else ('old', 'new')
            script.append([_tool_call('patch-1', 'apply_patch',
                                      {'patch_text': _patch(old_line, new_line)}), 'data: [DONE]\n\n'])
            script.append(_answer('Patched.'))
            if not recover:
                submit = mount.client.submit_patch

                async def crash_after_commit(admission):
                    settlement = await submit(admission)
                    assert settlement.kind == 'verified_commit', settlement
                    print("HV2_GUEST_APP_PATCH_COMMITTED_BEFORE_CRASH", flush=True)
                    # Simulated application crash: the broker committed and the
                    # durable reservation exists; the outcome was never recorded.
                    os._exit(CRASH_AFTER_COMMIT)

                mount.client.submit_patch = crash_after_commit
            first_round = len(rounds)
            text = await post(client, 'Update draft.txt in my workspace: change the first line '
                                      f'from "{old_line}" to "{new_line}".')
            offered = {t['function']['name'] for t in rounds[first_round].get('tools') or ()}
            assert 'apply_patch' in offered and not offered & {'write_file', 'edit_file', 'host_shell'}, offered
            events = [json.loads(line[6:]) for line in text.splitlines()
                      if line.startswith('data: {')]
            patch = [e for e in events if e.get('type') == 'tool_output' and e.get('tool') == 'apply_patch']
            assert patch and patch[0].get('operation_settlement') == 'verified_commit', text[-7000:]
            assert 'Patched.' in text
            settled, pending = _patch_settlements(mount.effects_dir)
            assert pending == 0 and len(settled) == 2 and all(
                s is not None and s.kind == 'verified_commit' for s in settled), settled
            print("HV2_GUEST_APP_BROKER_PATCH_OK", flush=True)
            if recover:
                await _protected_reads_and_policies(client, post, script, mount)


def _events(text):
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith('data: {')]


async def _protected_reads_and_policies(client, post, script, mount):
    """Restart boot, distinct UIDs: broker-mediated read, the exact card under
    Ask, then Auto activated on the real policy route continues without one."""
    script.clear()
    script.append([_tool_call('read-1', 'read_file', {'path': 'draft.txt'}), 'data: [DONE]\n\n'])
    script.append(_answer('Read.'))
    events = _events(await post(client, 'Read draft.txt in my workspace.'))
    read = [e for e in events if e.get('type') == 'tool_output' and e.get('tool') == 'read_file']
    assert read and read[0]['output'].startswith('newer\n'), json.dumps(read)[:2000]
    print("HV2_GUEST_PROTECTED_READ_OK", flush=True)

    ask = 'Read draft.txt in my workspace, then change the first line from "newer" to "newest".'
    script.clear()
    script.append([_tool_call('read-2', 'read_file', {'path': 'draft.txt'}), 'data: [DONE]\n\n'])
    script.append([_tool_call('patch-2', 'apply_patch', {'patch_text': _patch('newer', 'newest')}),
                   'data: [DONE]\n\n'])
    script.append(_answer('Waiting.'))
    events = _events(await post(client, ask))
    cards = [e for e in events if e.get('type') == 'ask_user']
    assert len(cards) == 1 and cards[0]['data']['action']['tool'] == 'apply_patch', json.dumps(events)[-2000:]
    print("HV2_GUEST_ASK_CARD_OK", flush=True)

    url = f'/api/sessions/{SESSION}/execution-policy'
    response = await client.put(url, json={'mode': 'auto', 'lifetime_minutes': 30})
    assert response.status_code == 200 and response.json()['mode'] == 'auto', response.text
    grant = response.json()['grant']
    assert grant['permissions'] == ['workspace'] and grant['workspace'] == mount.scope.app_path, grant
    script.clear()
    script.append([_tool_call('read-3', 'read_file', {'path': 'draft.txt'}), 'data: [DONE]\n\n'])
    script.append([_tool_call('patch-3', 'apply_patch', {'patch_text': _patch('newer', 'newest')}),
                   'data: [DONE]\n\n'])
    script.append(_answer('Auto patched.'))
    events = _events(await post(client, ask))
    assert not [e for e in events if e.get('type') == 'ask_user'], json.dumps(events)[-2000:]
    patch = [e for e in events if e.get('type') == 'tool_output' and e.get('tool') == 'apply_patch']
    assert patch and patch[0].get('operation_settlement') == 'verified_commit', json.dumps(patch)[:2000]
    response = await client.delete(url)
    assert response.status_code == 200 and response.json()['mode'] == 'ask', response.text
    print("HV2_GUEST_AUTO_POLICY_OK", flush=True)

    response = await client.put(url, json={'mode': 'yolo', 'permissions': ['workspace'], 'lifetime_minutes': 1})
    assert response.status_code == 200 and response.json()['grant']['permissions'] == ['workspace'], response.text
    script[:] = [[_tool_call('patch-yolo', 'apply_patch', {'patch_text': _patch('newest', 'yolo')}),
                  'data: [DONE]\n\n'], _answer('YOLO patched.')]
    events = _events(await post(client, 'Update draft.txt in my workspace from "newest" to "yolo".'))
    assert not [e for e in events if e.get('type') == 'ask_user'], events[-8:]
    assert any(e.get('tool') == 'apply_patch' and e.get('operation_settlement') == 'verified_commit'
               for e in events), events[-8:]
    response = await client.post(url + '/complete')
    assert response.status_code == 200 and response.json()['grant']['status'] == 'completed', response.text
    script[:] = [[_tool_call('patch-after-yolo', 'apply_patch', {'patch_text': _patch('yolo', 'unexpected')}),
                  'data: [DONE]\n\n'], _answer('Waiting.')]
    events = _events(await post(client, 'Update draft.txt in my workspace from "yolo" to "unexpected".'))
    assert any(e.get('type') == 'ask_user' for e in events), events[-8:]
    assert not any(e.get('operation_settlement') == 'verified_commit' for e in events), events[-8:]
    print("HV2_GUEST_YOLO_POLICY_OK", flush=True)

    response = await client.put(url, json={'mode': 'auto', 'lifetime_minutes': 1})
    assert response.status_code == 200 and response.json()['mode'] == 'auto', response.text
    command = "test -r /workspace/draft.txt && test ! -e /run-private && printf '%s\\n' isolated > shell-view.txt"
    script[:] = [[_tool_call('protected-shell', 'bash', {'command': command}), 'data: [DONE]\n\n'],
                 _answer('The command ran in a disposable copy.')]
    events = _events(await post(client, 'Run a shell command in this workspace and write shell-view.txt.'))
    output = next((e for e in events if e.get('type') == 'tool_output' and e.get('tool') == 'bash'), {})
    view = output.get('workspace_view', {})
    if output.get('containment', {}).get('executed') is False:
        import shutil
        import subprocess
        from src import containment

        probe = subprocess.run([
            '/usr/bin/bwrap', '--die-with-parent', '--unshare-pid', '--ro-bind', '/', '/',
            '--proc', '/proc', '--dev', '/dev', '/bin/true',
        ], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        print("HV2_GUEST_PROTECTED_PROBE", shutil.which('bwrap'), probe.returncode,
              containment._bwrap_available(), output['containment']['mechanism'], probe.stderr.strip(), flush=True)
        assert output.get('exit_code') == 1 and not view and 'command not executed' in output['error']
        assert 'This command ran' not in output['output']
        print("HV2_GUEST_PROTECTED_COMMAND_REFUSED", flush=True)
        return
    assert output.get('exit_code') == 0 and view.get('applied') is False, json.dumps(output)[:2500]
    assert 'network' in output.get('containment', {}).get('enforced', []), json.dumps(output)[:2500]
    assert view.get('changed') == [['add', 'shell-view.txt']] and 'Nothing was written' in output['output']
    script[:] = [[_tool_call('verify-view-uncommitted', 'read_file', {'path': 'shell-view.txt'}), 'data: [DONE]\n\n'],
                 _answer('The file is not in the protected workspace.')]
    events = _events(await post(client, 'Read shell-view.txt in my workspace.'))
    assert any(e.get('tool') == 'read_file' and e.get('exit_code') == 1 for e in events), events[-8:]
    script[:] = [[_tool_call('commit-view', 'apply_patch', {'patch_text': view['proposed_patch']}),
                  'data: [DONE]\n\n'], _answer('The broker saved the change.')]
    events = _events(await post(client, 'Create shell-view.txt in my workspace from the proposed changes.'))
    assert any(e.get('tool') == 'apply_patch' and e.get('operation_settlement') == 'verified_commit'
               for e in events), events[-8:]
    print("HV2_GUEST_PROTECTED_COMMAND_OK", flush=True)
