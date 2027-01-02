"""Real authenticated HTTP ingress selects canonical execution when configured."""
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]

PROBE = r'''
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import threading
from unittest.mock import MagicMock

from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)
sys.modules['fastembed'] = MagicMock()

from httpx import ASGITransport, AsyncClient
import app
from core.database import ChatMessage as DbMessage, Document, ModelEndpoint, Session as DbSession, SessionLocal
from src.agent_runtime.project_authority import create_project, bind_session_project
from src.agent_runtime import canonical_adapter

class Provider(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def log_message(self, *args):
        pass
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['content-length'])))
        messages = request['messages']
        self.server.requests.append(messages)
        user = next((str(item.get('content') or '') for item in reversed(messages)
                     if item.get('role') == 'user'), '')
        if 'native-document' in user and not any(item.get('role') == 'tool' for item in messages):
            delta = {'tool_calls': [{'index': 0, 'id': 'native-doc-call', 'type': 'function',
                'function': {'name': 'create_document', 'arguments': json.dumps({
                    'title': 'Native ingress document', 'language': 'markdown',
                    'content': '# Native ingress proof'})}}]}
            finish = 'tool_calls'
        elif 'attachment-reader' in user and request.get('tools') and not any(item.get('role') == 'tool' for item in messages):
            import re
            selector = re.search(r'odysseus://attachment/[A-Za-z0-9_.-]+', str(messages))
            if not selector:
                self.send_error(400, 'Canonical attachment reference is missing')
                return
            delta = {'tool_calls': [{'index': 0, 'id': 'attachment-read', 'type': 'function',
                'function': {'name': 'read_file', 'arguments': json.dumps({
                    'path': selector.group(), 'offset': 2, 'limit': 1})}}]}
            finish = 'tool_calls'
        elif 'workspace-discovery' in user and not any(item.get('role') == 'tool' for item in messages):
            delta = {'tool_calls': [{'index': 0, 'id': 'native-workspace-call', 'type': 'function',
                'function': {'name': 'get_workspace', 'arguments': '{}'}}]}
            finish = 'tool_calls'
        else:
            delta, finish = {'content': 'Canonical fixture answer.'}, 'stop'
        body = ('data: ' + json.dumps({'choices': [{'index': 0,
            'delta': delta, 'finish_reason': finish}]}) + '\n\ndata: [DONE]\n\n').encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

with ThreadingHTTPServer(('127.0.0.1', 0), Provider) as provider:
    provider.requests = []
    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()
    try:
        auth = app.app.state.auth_manager
        assert auth.setup('alice', 'fixture-password-1234')
        manager = app.app.state.session_manager
        endpoint = f'http://127.0.0.1:{provider.server_port}/v1'
        with SessionLocal() as db:
            db.add(ModelEndpoint(id='fixture-ep', name='Fixture', owner='alice',
                base_url=endpoint, is_enabled=True, cached_models='["fixture-model"]',
                pinned_models='[]', hidden_models='[]', supports_tools=True))
            db.commit()
        manager.create_session('active-http', 'Active',
            endpoint, 'fixture-model', owner='alice')
        if os.getenv('ODYSSEUS_HV2_NATIVE_HTTP') == '1':
            sess_obj = manager.get_session('active-http')
            sess_obj.max_tokens_override = 4000
            sess_obj.context_length_override = 30000
            sess_obj.temperature_override = 1.0
        with SessionLocal() as db:
            if os.getenv('ODYSSEUS_HV2_NATIVE_HTTP') == '1':
                db_sess = db.query(DbSession).filter(DbSession.id == 'active-http').one()
                db_sess.max_tokens_override = 4000
                db_sess.context_length_override = 30000
                db_sess.temperature_override = 1.0
            raw = db.connection().connection
            create_project(raw, 'ingress-project', 'alice', 'Ingress')
            bind_session_project(raw, 'active-http', 'ingress-project', 'alice')
            db.commit()
        calls = []
        original = canonical_adapter.stream_execution
        async def observed(options, profile):
            calls.append((
                options.get('session_id'),
                profile,
                {
                    'max_tokens': options.get('max_tokens'),
                    'max_rounds': options.get('max_rounds'),
                    'context_length': options.get('context_length'),
                    'temperature': options.get('temperature'),
                },
            ))
            async for event in original(options, profile):
                yield event
        canonical_adapter.stream_execution = observed

        from routes import chat_routes
        from src import agent_loop

        obsolete_attempts = []
        def obsolete_stream(*args, **kwargs):
            obsolete_attempts.append('legacy stream entry')
            raise AssertionError('HTTP routed through an obsolete stream entry')

        chat_routes.stream_agent_loop = obsolete_stream
        agent_loop.stream_agent_loop = obsolete_stream

        async def main():
            async with app.app.router.lifespan_context(app.app):
                if os.getenv('ODYSSEUS_HV2_ACTIVATE') == '1':
                    assert app.app.state._native_arbitration is not None
                async with AsyncClient(transport=ASGITransport(app=app.app),
                                       base_url='http://testserver') as client:
                    denied = await client.post('/api/chat_stream', data={
                        'session': 'active-http', 'message': 'Unauthenticated attempt',
                        'mode': 'agent'})
                    assert denied.status_code in (401, 403), denied.text
                    login = await client.post('/api/auth/login', json={
                        'username': 'alice', 'password': 'fixture-password-1234'})
                    assert login.status_code == 200, login.text
                    response = await client.post('/api/chat_stream', data={
                        'session': 'active-http', 'message': 'Tell me a short story.',
                        'mode': 'agent', 'use_rag': 'false', 'no_memory': 'true',
                        'no_documents': 'true', 'compare_mode': 'false'})
                    assert response.status_code == 200, response.text
                    assert 'Canonical fixture answer.' in response.text, response.text
                    assert 'data: [DONE]' in response.text, response.text
                    if os.getenv('ODYSSEUS_HV2_NATIVE_HTTP') == '1':
                        for prompt in ('Create a native-document now.',):
                            operation = await client.post('/api/chat_stream', data={
                                'session': 'active-http', 'message': prompt,
                                'mode': 'agent', 'use_rag': 'false', 'no_memory': 'true',
                                'no_documents': 'true', 'compare_mode': 'false'})
                            assert operation.status_code == 200, operation.text
                            assert 'data: [DONE]' in operation.text, operation.text
                    else:
                        workspace = await client.post('/api/chat_stream', data={
                            'session': 'active-http', 'message': 'Run workspace-discovery now.',
                            'mode': 'agent', 'use_rag': 'false', 'no_memory': 'true',
                            'no_documents': 'true', 'compare_mode': 'false'})
                        assert workspace.status_code == 200, workspace.text
                        assert 'data: [DONE]' in workspace.text, workspace.text
                        assert 'get_workspace' in workspace.text, workspace.text
                        assert 'failure_kind' not in workspace.text, workspace.text
                        with SessionLocal() as db:
                            db.add(Document(id='visible-editor', owner='alice',
                                session_id='active-http', is_active=True,
                                title='Fixture note', current_content='Scoped editor fixture text.'))
                            db.commit()
                        editor = await client.post('/api/chat_stream', data={
                            'session': 'active-http', 'message': 'Summarize the visible note.',
                            'mode': 'agent', 'use_rag': 'false', 'no_memory': 'true',
                            'active_doc_id': 'visible-editor', 'active_doc_state': 'visible',
                            'compare_mode': 'false'})
                        assert editor.status_code == 200 and 'data: [DONE]' in editor.text, editor.text
                        notes = [item for packet in provider.requests for item in packet
                                 if 'Scoped editor fixture text.' in str(item.get('content'))]
                        assert notes and all(item['role'] == 'user' for item in notes), notes
                        upload = await client.post('/api/upload', files={
                            'files': ('attachment.txt', b'first line\nAuthenticated uploaded bytes.\n', 'text/plain'),
                        })
                        assert upload.status_code == 200, upload.text
                        upload_id = upload.json()['files'][0]['id']
                        attached = await client.post('/api/chat_stream', data={
                            'session': 'active-http', 'message': 'Read this attached document (attachment-reader).',
                            'mode': 'agent', 'use_rag': 'false', 'no_memory': 'true', 'no_documents': 'true',
                            'compare_mode': 'false', 'attachments': json.dumps([upload_id]),
                            'active_doc_state': 'closed',
                        })
                        assert attached.status_code == 200 and 'data: [DONE]' in attached.text, attached.text
                        events = [json.loads(line[6:]) for line in attached.text.splitlines()
                                  if line.startswith('data: {')]
                        read_receipts = [event for event in events if event.get('type') == 'tool_output'
                                         and event.get('tool') == 'read_file']
                        assert read_receipts, events
                        receipt = read_receipts[0]
                        assert receipt['operation_succeeded'], receipt
                        assert 'Authenticated uploaded bytes.' in receipt['output'], receipt
                        assert 'first line' not in receipt['output'], receipt
                assert calls and calls[0][0] == 'active-http', calls
                if os.getenv('ODYSSEUS_HV2_NATIVE_HTTP') == '1':
                    assert calls[0][2] == {
                        'max_tokens': 4000,
                        'max_rounds': 20,
                        'context_length': 30000,
                        'temperature': 1.0,
                    }, calls[0][2]
                with SessionLocal() as db:
                    rows = db.query(DbMessage).filter(DbMessage.session_id == 'active-http').all()
                    assert any(row.role == 'user' for row in rows)
                    assert any(row.role == 'assistant' and 'Canonical fixture answer.' in row.content for row in rows)
                assert not obsolete_attempts, obsolete_attempts
                if os.getenv('ODYSSEUS_HV2_ACTIVATE') == '1':
                    assert app.app.state._hv2_effective_config['canonical_ingress'] is True
                if os.getenv('ODYSSEUS_HV2_NATIVE_HTTP') == '1':
                    assert app.app.state._hv2_effective_config['native_http'] is True
                    with app.app.state._native_arbitration.binding.store.inspect_snapshot() as raw:
                        assert raw.execute("SELECT COUNT(*) FROM b2_executions WHERE state='closed'").fetchone()[0] == 2
                        assert raw.execute("SELECT COUNT(*) FROM b2_document_creations").fetchone()[0] == 1
                    with SessionLocal() as db:
                        assert db.query(Document).filter(Document.title == 'Native ingress document').count() == 1
        asyncio.run(main())
        print('ACTIVE_CANONICAL_HTTP_OK')
    finally:
        provider.shutdown()
        thread.join()
'''


import pytest


@pytest.mark.parametrize(
    'activated,native', [(False, False), (True, False), (True, True)],
    ids=['engineering-default', 'canonical-compatibility', 'native-worker'],
)
def test_authenticated_canonical_http_turn(tmp_path, activated, native):
    data = tmp_path / 'data'
    (data / 'effects').mkdir(parents=True)
    env = {**os.environ,
           "ODYSSEUS_BROWSER_AUTO_INSTALL": "0",
           'ODYSSEUS_DATA_DIR': str(data), 'DATABASE_URL': f"sqlite:///{data / 'app.db'}",
           'ODYSSEUS_HV2_ACTIVATE': str(int(activated)),
           'ODYSSEUS_CANONICAL_ENGINE_CANDIDATE': str(int(activated)),
           'ODYSSEUS_HV2_NATIVE_HTTP': '1' if native else '0',
           'ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED': '1', 'AUTH_ENABLED': 'true',
           'LOCALHOST_BYPASS': 'false', 'CHROMADB_PORT': '59999',
           'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1',
           'PYTHONDONTWRITEBYTECODE': '1'}
    result = subprocess.run([sys.executable, '-B', '-c', PROBE], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout[-2500:] + result.stderr[-5000:]
    assert 'ACTIVE_CANONICAL_HTTP_OK' in result.stdout
