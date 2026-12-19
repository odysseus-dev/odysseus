"""Adversarial lifecycle transitions, including blocked callbacks and stale work."""
import asyncio
import threading
from dataclasses import FrozenInstanceError, replace

import pytest

from src.agent_runtime.capability_registry import CapabilityRegistry, PluginState, PluginStateError


def setup_plugin(registry=None, origin='plugin'):
    r = registry or CapabilityRegistry()
    p = r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice', origin=origin)
    d = r.register_tool(p.handle, 'tool', {'type': 'object'})
    return r, p, d


def current(r):
    return r.snapshot().plugins[0]


@pytest.mark.parametrize('origin', ['plugin', 'integration'])
def test_complete_revocation_teardown_reregister_initialize_reconnect_bypass_closed(origin):
    r, p, d = setup_plugin(origin=origin)
    builtin = r.get('read_file')
    r.initialize(p.handle)
    old = r.snapshot()
    revocation = r.revoke(origin, 'p')
    assert current(r).state == PluginState.REVOKED
    for step in [lambda: r.teardown(p.handle),
                 lambda: r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice', origin=origin),
                 lambda: r.initialize(p.handle),
                 lambda: r.initialize(p.handle, reconnect=True),
                 lambda: r.fail(p.handle),
                 lambda: r.register_tool(p.handle, 'replacement', {})]:
        try:
            step()
        except PluginStateError:
            pass
        assert current(r).state == PluginState.REVOKED
        assert r.get(d.tool_id).lifecycle_state == 'revoked'
    assert r.revoke(origin, 'p') == revocation
    assert r.refresh().revocations == (revocation,)
    assert old.catalog[d.tool_id].lifecycle_state == 'active'
    assert r.get('read_file') == builtin
    with pytest.raises(ValueError):
        r.revoke('builtin', 'odysseus')


def test_revoked_identity_cannot_register_even_if_never_previously_registered():
    r = CapabilityRegistry()
    r.revoke('plugin', 'p')
    with pytest.raises(PluginStateError):
        r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='new-owner', version='2')


def test_teardown_reregister_fences_all_old_handles_and_contracts():
    r, p, d = setup_plugin()
    r.initialize(p.handle)
    r.teardown(p.handle)
    assert r.get(d.tool_id) is None
    new = r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice')
    new_d = r.register_tool(new.handle, 'tool', d.schema)
    assert new.handle.generation > p.handle.generation
    assert new_d.descriptor_id != d.descriptor_id
    for action in [lambda: r.initialize(p.handle), lambda: r.teardown(p.handle),
                   lambda: r.fail(p.handle), lambda: r.register_tool(p.handle, 'old', {})]:
        with pytest.raises(PluginStateError, match='Stale'):
            action()
    r.initialize(new.handle)
    assert r.get(new_d.tool_id).lifecycle_state == 'active'


def test_foreign_registry_handle_cannot_reuse_matching_generation():
    one, p, old = setup_plugin()
    two, q, new = setup_plugin()
    assert old.descriptor_id != new.descriptor_id
    assert p.handle.generation == q.handle.generation
    with pytest.raises(PluginStateError, match='Foreign'):
        two.initialize(p.handle)
    assert current(two).state == PluginState.REGISTERED


def test_records_and_handles_are_frozen_no_mutation_reactivation():
    r, p, _ = setup_plugin()
    r.revoke('plugin', 'p')
    with pytest.raises(FrozenInstanceError):
        current(r).state = PluginState.ACTIVE
    with pytest.raises(FrozenInstanceError):
        p.handle.generation = 9
    assert current(r).state == PluginState.REVOKED


@pytest.mark.parametrize('reconnect', [False, True])
@pytest.mark.parametrize('interruption', ['revoke', 'teardown', 'replace', 'fail'])
@pytest.mark.parametrize('callback_error', [False, True])
def test_blocked_initializer_concurrent_transition_cannot_publish_stale_result(reconnect, interruption, callback_error):
    r, p, d = setup_plugin()
    if reconnect:
        r.initialize(p.handle)
        r.fail(p.handle)
    entered, release, read_done = threading.Event(), threading.Event(), threading.Event()
    outcomes = []
    def initializer():
        entered.set()
        assert release.wait(4), 'test did not release callback'
        if callback_error:
            raise RuntimeError('stale callback failed')
    def initialize():
        try:
            outcomes.append(r.initialize(p.handle, initializer, reconnect=reconnect))
        except BaseException as e:
            outcomes.append(e)
    worker = threading.Thread(target=initialize)
    worker.start()
    reader = None
    try:
        assert entered.wait(2)
        assert current(r).state == PluginState.INITIALIZING
        # Synchronize the assertion using an event instead of a sleep-based
        # latency test; the initializer remains blocked throughout the read.
        def read():
            assert r.get('read_file').lifecycle_state == 'active'
            assert r.snapshot().catalog['manage_calendar'].origin == 'builtin'
            read_done.set()
        reader = threading.Thread(target=read)
        reader.start()
        assert read_done.wait(0.5), 'builtin reads blocked behind optional callback'
        if interruption == 'revoke':
            r.revoke('plugin', 'p')
            expected = PluginState.REVOKED
        elif interruption in {'teardown', 'replace'}:
            r.teardown(p.handle)
            expected = PluginState.TEARDOWN
            if interruption == 'replace':
                new = r.register_plugin('p', manifest={'producer.py': 'a' * 64}, owner='alice', version='2')
                r.register_tool(new.handle, 'tool', {'type': 'object'})
                r.initialize(new.handle)
                expected = PluginState.ACTIVE
        else:
            r.fail(p.handle)
            expected = PluginState.DEGRADED
        snap = r.snapshot()
        assert current(r).state == expected
    finally:
        release.set()
        worker.join(5)
        if reader: reader.join(2)
    assert not worker.is_alive()
    assert isinstance(outcomes[0], PluginStateError)
    assert r.snapshot() == snap  # stale success AND failure publish nothing


def test_revoke_from_inside_initializer_never_overwritten():
    r, p, d = setup_plugin()
    with pytest.raises(PluginStateError, match='superseded'):
        r.initialize(p.handle, lambda: r.revoke('plugin', 'p'))
    assert current(r).state == PluginState.REVOKED
    assert r.get(d.tool_id).lifecycle_state == 'revoked'


@pytest.mark.parametrize('error', [RuntimeError, KeyboardInterrupt, asyncio.CancelledError, SystemExit])
def test_callback_failure_settles_state_and_keeps_builtins_independent(error):
    r, p, d = setup_plugin()
    def callback():
        raise error('controlled')
    if issubclass(error, Exception):
        r.initialize(p.handle, callback)
    else:
        with pytest.raises(error):
            r.initialize(p.handle, callback)
    failed = current(r)
    assert failed.state == PluginState.FAILED and failed.error_count == 1
    assert failed.last_error == error.__name__  # no arbitrary private exception text in snapshot
    assert r.get(d.tool_id).lifecycle_state == 'unavailable'
    assert r.get('read_file').lifecycle_state == 'active'
    r.initialize(p.handle, reconnect=True)
    assert current(r).state == PluginState.ACTIVE and current(r).error_count == 0


def test_baseexception_after_revocation_preserves_terminal_transition():
    r, p, _ = setup_plugin()
    def callback():
        r.revoke('plugin', 'p')
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        r.initialize(p.handle, callback)
    assert current(r).state == PluginState.REVOKED


def test_awaitable_callback_result_does_not_publish_active():
    r, p, _ = setup_plugin()
    async def async_work():
        return True
    r.initialize(p.handle, lambda: async_work())
    assert current(r).state == PluginState.FAILED
    assert current(r).last_error == 'TypeError'


async def test_callback_cannot_block_application_event_loop():
    r, p, _ = setup_plugin()
    ran = []
    with pytest.raises(PluginStateError, match='isolated'):
        r.initialize(p.handle, lambda: ran.append(True))
    assert not ran and current(r).state == PluginState.REGISTERED
    await asyncio.to_thread(r.initialize, p.handle, lambda: ran.append(True))
    assert ran == [True] and current(r).state == PluginState.ACTIVE


def test_async_callback_function_rejected_before_state_change():
    r, p, _ = setup_plugin()
    async def callback():
        pass
    with pytest.raises(TypeError):
        r.initialize(p.handle, callback)
    assert current(r).state == PluginState.REGISTERED


def test_same_generation_old_attempt_cannot_overwrite_new_reconnect():
    r, p, _ = setup_plugin()
    def callback():
        r.fail(p.handle)
        r.initialize(p.handle, reconnect=True)
    with pytest.raises(PluginStateError, match='superseded'):
        r.initialize(p.handle, callback)
    assert current(r).state == PluginState.ACTIVE and current(r).attempt > 1


@pytest.mark.parametrize('state', [PluginState.ACTIVE, PluginState.REVOKED, PluginState.TEARDOWN])
def test_reconnect_only_from_failed_or_degraded(state):
    r, p, _ = setup_plugin()
    if state == PluginState.ACTIVE: r.initialize(p.handle)
    elif state == PluginState.REVOKED: r.revoke('plugin', 'p')
    else: r.teardown(p.handle)
    before = r.snapshot()
    with pytest.raises(PluginStateError):
        r.initialize(p.handle, reconnect=True)
    assert r.snapshot() == before
