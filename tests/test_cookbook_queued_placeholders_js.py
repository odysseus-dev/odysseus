"""Queued download identities must not enter real-session status monitoring."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def run_case(data):
    if shutil.which('node') is None:
        pytest.skip('node is not available')
    # Actual full module, with browser/storage/network/clock ports and test-only
    # exports of its private monitors. No queue or reconciliation code replaced.
    harness = (ROOT / 'tests' / 'helpers' / 'cookbook_queued_placeholders.mjs').read_text()
    result = subprocess.run(
        ['node','--experimental-vm-modules','--input-type=module','-e',harness],
        cwd=ROOT,input=json.dumps(data),text=True,capture_output=True,timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


def task(sid, status='running'):
    return {'id':sid,'sessionId':sid,'type':'download','status':status,'name':'owned fixture','payload':{'repo_id':'owned/fixture'},'ts':1794526800000}


@pytest.mark.parametrize('status', ['queued','running'])
def test_pending_placeholder_ignores_stopped_backend_report(status):
    busy = {**task('cookbook-busy'), 'payload': {'repo_id': 'owned/other'}}
    result = run_case({'tasks':[task('queue-owned',status), busy],'live':[{'session_id':'queue-owned','type':'download','status':'stopped'}]})
    assert result['tasks'][0]['status'] == status


def test_real_stopped_download_is_still_marked_crashed():
    result = run_case({'tasks':[task('cookbook-owned')],'live':[{'session_id':'cookbook-owned','type':'download','status':'stopped'}]})
    assert result['tasks'][0]['status'] == 'crashed'


SERVER = {**task('serve-owned'), 'type': 'serve', 'payload': {'repo_id': 'owned/fixture', '_cmd': 'llama-server --port 8080'}}


def poll_server(local, live):
    result = run_case({'tasks': [{**SERVER, **local}], 'live': [{'session_id': 'serve-owned', 'type': 'serve', **live}]})
    return result['tasks'][0]


@pytest.mark.parametrize('status', ['running', 'ready'])
def test_a_host_that_cannot_be_reached_changes_nothing(status):
    before = {'status': status, '_serveReady': status == 'ready'}
    after = poll_server(before, {'status': 'unknown', 'output_tail': ''})
    assert {key: after[key] for key in before} == before


def test_a_server_that_crashed_is_no_longer_ready():
    up = 'Application startup complete'
    assert poll_server({'output': up}, {'status': 'ready', 'output_tail': up})['status'] == 'ready'

    after = poll_server({'status': 'ready', '_serveReady': True, 'output': up}, {
        'status': 'error', 'exit_code': 1, 'output_tail': f'{up}\n=== Process exited with code 1 ==='})
    assert (after['status'], after['_serveReady'], after['exit_code']) == ('error', False, 1)


def test_a_stopped_server_with_a_ready_line_in_its_log_stays_stopped():
    after = poll_server({'status': 'ready', '_serveReady': True}, {
        'status': 'stopped', 'output_tail': 'Application startup complete'})
    assert (after['status'], after['_serveReady']) == ('stopped', False)


def quant(sid, name, status):
    return {**task(sid, status), 'payload': {'repo_id': 'owned/fixture-GGUF', 'include': f'*{name}*'}}


def test_the_queue_moves_on_while_cookbook_is_closed():
    result = run_case({
        'tasks': [quant('cookbook-owned', 'Q4_K_M', 'running'), quant('queue-owned', 'Q8_0', 'queued')],
        'live': [{'session_id': 'cookbook-owned', 'type': 'download', 'status': 'completed', 'output_tail': 'DOWNLOAD_OK'}]})

    # Another quant of the same repository is another download, not a repeat.
    assert [call['include'] for call in result['calls']] == ['*Q8_0*']
    assert [(t['sessionId'], t['status']) for t in result['tasks']] == [
        ('cookbook-owned', 'done'), ('cookbook-started-1', 'running')]


def test_the_queue_waits_while_a_download_is_running():
    result = run_case({
        'tasks': [quant('cookbook-owned', 'Q4_K_M', 'running'), quant('queue-owned', 'Q8_0', 'queued')],
        'live': [{'session_id': 'cookbook-owned', 'type': 'download', 'status': 'running'}]})

    assert result['calls'] == []
    assert [t['status'] for t in result['tasks']] == ['running', 'queued']


def test_untracked_placeholder_is_not_adopted_as_a_dead_session():
    result = run_case({'live':[{'session_id':'queue-owned','type':'download','status':'stopped'}]})
    assert result['tasks'] == []


def test_real_external_download_is_still_adopted():
    result = run_case({'live':[{'session_id':'cookbook-owned','type':'download','status':'completed'}]})
    assert len(result['tasks']) == 1
    assert result['tasks'][0]['sessionId'] == 'cookbook-owned'
    assert result['tasks'][0]['status'] == 'done'


@pytest.mark.parametrize('status', ['queued','running'])
def test_placeholder_never_starts_tmux_reconnect(status):
    result = run_case({'kind':'reconnect','task':task('queue-owned',status)})
    assert result['calls'] == []


def test_real_identity_still_reconnects_after_launch():
    result = run_case({'kind':'reconnect','task':task('cookbook-owned')})
    assert len(result['calls']) == 1
    assert 'capture-pane -t cookbook-owned ' in result['calls'][0]


def serve():
    return {**SERVER, 'output': 'Application startup complete', '_serveReady': True}


@pytest.mark.parametrize('remembered', ['', 'removed-install'])
def test_models_of_a_replaced_install_are_forgotten(remembered):
    state = {'installId': 'this-install', 'env': {'servers': [{'host': ''}]}, 'tasks': []}
    result = run_case({'tasks': [serve()], 'installId': remembered, 'state': state})
    assert result['tasks'] == []


def test_models_of_this_install_are_kept():
    state = {'installId': 'this-install', 'env': {'servers': [{'host': ''}]}, 'tasks': []}
    result = run_case({'tasks': [serve()], 'installId': 'this-install', 'state': state})
    assert [item['sessionId'] for item in result['tasks']] == ['serve-owned']
