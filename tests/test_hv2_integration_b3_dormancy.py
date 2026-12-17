"""Integration-owned guards for the dormant B3 engine and B2 durability candidates.

Integration owns feature activation and every production enrollment. These
tests make any new production caller, environment default or durable
attachment path a deliberate, reviewed change instead of an accident.
"""
import ast
import asyncio
import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_main_compact_lifecycle import _request

ROOT = Path(__file__).resolve().parents[1]
DONE = 'data: [DONE]\n\n'
PRODUCTION = [ROOT / 'app.py', *[path for folder in ('src', 'core', 'backend', 'routes')
                                 for path in (ROOT / folder).rglob('*.py')]]


def _relative(path):
    return path.relative_to(ROOT).as_posix()


def _sources():
    for path in PRODUCTION:
        yield _relative(path), path.read_text(encoding='utf-8')


def test_production_code_never_enrolls_or_enables_the_candidate():
    offenders = []
    for name, text in _sources():
        if name == 'src/agent_runtime/canonical_selection.py':
            continue
        if 'ODYSSEUS_CANONICAL_ENGINE_CANDIDATE' in text and name != 'core/database.py':
            offenders.append(f'{name}: environment switch')
        # canonical_adapter only re-exports the synthetic enrollment API.
        if name != 'src/agent_runtime/canonical_adapter.py' and 'candidate_enrollment' in text:
            offenders.append(f'{name}: enrollment')
    assert offenders == []


def test_live_d13_has_no_production_enrollment_issuer():
    held_callers, route_claims = [], []
    for name, source in _sources():
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            symbol = getattr(node.func, 'id', getattr(node.func, 'attr', None))
            assert symbol != 'enroll_live_d13', name
            if symbol == 'enroll_held_invocation':
                held_callers.append(name)
            elif symbol == 'claim_live_d13':
                route_claims.append(name)
    assert held_callers == ['src/agent_runtime/live_d13.py']
    assert route_claims == ['routes/chat_routes.py']


def test_legacy_journal_does_not_load_durability_and_receipt_alias_is_nominal():
    code = """
import asyncio, sys
from src.agent_runtime import journal, runtime_hooks
from src.tool_types import ToolBlock

async def producer():
    return {"exit_code": 0}

@journal.record_action
async def dispatch(block):
    return "inert", await journal.dispatched(producer())

with journal.bind_journal(journal.ActionJournal()) as actions:
    assert asyncio.run(dispatch(ToolBlock("write_file", "{}"))) == ("inert", {"exit_code": 0})
    assert actions.actions[0].execution_id is not None
assert not any(name.startswith("src.agent_runtime.durability") for name in sys.modules)

from src.agent_runtime.runtime_hooks import SettlementV1
from src.agent_runtime.durability.contracts import SettlementV1 as CanonicalReceipt
assert SettlementV1 is CanonicalReceipt

from src.agent_runtime import invocation_holder
assert runtime_hooks._BOUND_RESOLVER.get() is None
assert not runtime_hooks._ENROLLED_JOURNALS
"""
    result = subprocess.run([sys.executable, '-B', '-c', code], cwd=ROOT,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('order', [
    ['core.session_manager', 'app'],
    ['app', 'src.agent_loop', 'core.session_manager'],
])
def test_normal_startup_imports_leave_candidates_unloaded(tmp_path, order):
    # A fresh interpreter prevents collection-time candidate imports hiding
    # startup enrollment. Use only private data and the existing offline guard.
    env = dict(os.environ)
    for name in ('HOME', 'ODYSSEUS_DATA_DIR', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME',
                 'XDG_DATA_HOME', 'XDG_RUNTIME_DIR', 'TMPDIR'):
        directory = tmp_path / name.lower()
        directory.mkdir()
        env[name] = str(directory)
    code = '''
import importlib, json, sys
from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)
for name in json.loads(sys.argv[1]):
    importlib.import_module(name)
prefixes = ('src.agent_runtime.durability', 'src.agent_runtime.canonical_',
            'src.agent_runtime.document_creation',
            'src.agent_runtime.capability_', 'src.evolving_memory', 'src.context_projection')
loaded = sorted(name for name in sys.modules if name.startswith(prefixes))
assert loaded == [], loaded
'''
    result = subprocess.run([sys.executable, '-B', '-c', code, json.dumps(order)],
                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_main_entry_cannot_carry_a_durable_attachment():
    from src.agent_loop import stream_agent_loop
    parameters = inspect.signature(inspect.unwrap(stream_agent_loop)).parameters
    assert 'durable_attachment' not in parameters
    assert all(p.kind is not inspect.Parameter.VAR_KEYWORD for p in parameters.values())


async def test_flag_without_enrollment_and_enrollment_without_flag_stay_legacy(monkeypatch):
    from src.agent_runtime.canonical_selection import candidate_enabled, candidate_enrollment
    monkeypatch.setenv('ODYSSEUS_CANONICAL_ENGINE_CANDIDATE', 'true')
    assert candidate_enabled() is False
    monkeypatch.delenv('ODYSSEUS_CANONICAL_ENGINE_CANDIDATE')
    with candidate_enrollment():
        assert candidate_enabled() is False


async def test_detached_chat_cannot_use_another_tasks_synthetic_enrollment(monkeypatch, security_admin):
    from routes.chat_routes import _stream_agent_with_execution_bridge
    from src import agent_runs, llm_core, shutdown
    from src.agent_runtime.canonical_selection import candidate_enabled, candidate_enrollment

    async def provider(*args, **kwargs):
        pytest.fail('A borrowed enrollment reached the model provider')
        yield DONE

    monkeypatch.setenv('ODYSSEUS_CANONICAL_ENGINE_CANDIDATE', 'true')
    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    monkeypatch.setattr(agent_runs, '_RUNS', {})
    monkeypatch.setattr(shutdown, 'is_shutting_down', lambda: False)
    options = _request(security_admin, session='detached-session', model='detached-model')
    with candidate_enrollment():
        assert candidate_enabled()
        run = agent_runs.start(options['session_id'], _stream_agent_with_execution_bridge(None, **options))
        try:
            await asyncio.wait_for(run.task, 5)
            assert candidate_enabled()
        finally:
            if run.evict_task is not None:
                run.evict_task.cancel()
                await asyncio.gather(run.evict_task, return_exceptions=True)

    assert run.status == 'error' and DONE not in run.buffer
    error, = [frame for frame in run.buffer if frame.startswith('event: error')]
    response = json.loads(error.partition('data: ')[2])
    assert (response['status'], response['phase']) == (400, 'admission')
