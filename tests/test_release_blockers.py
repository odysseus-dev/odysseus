"""Regression tests for 1.0.4 release blockers and security hardening."""
from __future__ import annotations

import json
import struct
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parents[1]


def _unpack_bpf(raw: bytes):
    return [struct.unpack("HBBI", raw[i : i + 8]) for i in range(0, len(raw), 8)]


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_landlock_seccomp_blocks_memory_probes_and_keeps_ordinary_chmod(machine):
    from src import landlock_launcher as ll

    _, numbers = ll.ARCHES[machine]
    insns = _unpack_bpf(ll.seccomp_filter(machine, abi=3, supervisor=100))
    for syscall_name in ("ptrace", "process_vm_readv", "process_vm_writev", "pidfd_getfd"):
        assert syscall_name in numbers
        # Each blocked syscall must appear in an equality check guarding a return-EPERM rule.
        assert any(code == 0x15 and k == numbers[syscall_name] for code, _, _, k in insns)
    # Only the owner's own access is protected; 0644 and 0755 stay allowed for pip, venv and shutil.copy.
    assert any(code == 0x54 and k == 0o600 for code, _, _, k in insns)
    assert not any(code == 0x54 and k == 0o677 for code, _, _, k in insns)


def test_model_policy_fails_closed_on_lookup_errors(monkeypatch):
    from src import model_policy

    monkeypatch.setattr(model_policy, "auth_disabled", lambda: False)

    def _boom(*args, **kwargs):
        raise RuntimeError("auth store unavailable")

    monkeypatch.setattr("core.auth.get_auth_manager", _boom)
    assert model_policy.allowed_models_for_owner("alice") == frozenset()

    class _BrokenMgr:
        is_configured = True

        def get_privileges(self, owner):
            raise RuntimeError("corrupt privs")

    assert model_policy.allowed_models_for_owner("alice", auth_manager=_BrokenMgr()) == frozenset()


def test_live_browser_imports_without_aiohttp():
    # A separate process: reloading the module here would leave other tests
    # with an outdated LiveBrowserError.
    code = ("import sys; sys.modules['aiohttp'] = None\nimport src.live_browser as lb\n"
            "try: lb._require_aiohttp()\nexcept RuntimeError as error: print(error)")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert "aiohttp" in done.stdout, done.stderr[-1500:]


def test_dockerfile_precreates_agent_browser_dir():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert ".agent-browser" in dockerfile


def test_backfill_legacy_task_authority_guards_recreated_and_non_admin(monkeypatch):
    import core.database as core_db
    from src import task_scheduler
    from src.agent_runtime.authority import restore_task_authority

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    core_db.Base.metadata.create_all(bind=engine, tables=[core_db.Session.__table__, core_db.ScheduledTask.__table__])
    SessionLocal = sessionmaker(bind=engine)
    stamp = 1790000000.0
    same_dt = datetime.fromtimestamp(stamp + 60, tz=timezone.utc).replace(tzinfo=None)
    stale_dt = datetime.fromtimestamp(stamp - 3600, tz=timezone.utc).replace(tzinfo=None)

    class _FakeAuth:
        is_configured = True
        users = {"alice": {"created": stamp}, "admin": {"created": stamp}}
        _config = {"deleting": {}}

        def get_user_created_stamp(self, username):
            return stamp if username in self.users else None

        def is_admin(self, username):
            return username == "admin"

    monkeypatch.setattr("core.auth.get_auth_manager", lambda *a, **kw: _FakeAuth())
    monkeypatch.setattr("src.owner_identity.auth_disabled", lambda: False)
    monkeypatch.setattr(task_scheduler, "owner_has_admin_task_privileges", lambda owner: owner == "admin")

    db = SessionLocal()
    try:
        db.add(core_db.ScheduledTask(
            id="t-null-same", owner="alice", name="null-same", prompt="hi",
            task_type="llm", status="active", output_target="session",
            request_authority_json=None, created_at=same_dt,
        ))
        from dataclasses import replace as _replace
        from src.agent_runtime.authority import RequestAuthority
        legacy_auth = _replace(RequestAuthority.admitted_empty(owner="alice"), owner_created=None)
        snap_no_gen = json.dumps({
            "task_input": ["hi", "llm", None],
            "authority": legacy_auth.to_dict(),
        })
        db.add(core_db.ScheduledTask(
            id="t-snap-same", owner="alice", name="snap-same", prompt="hi",
            task_type="llm", status="active", output_target="session",
            request_authority_json=snap_no_gen, created_at=same_dt,
        ))
        db.add(core_db.ScheduledTask(
            id="t-stale-recreated", owner="alice", name="stale", prompt="hi",
            task_type="llm", status="active", output_target="session",
            request_authority_json=None, created_at=stale_dt,
        ))
        db.add(core_db.ScheduledTask(
            id="t-nonadmin-mcp", owner="alice", name="mcp", prompt="hi",
            task_type="llm", status="active", output_target="mcp__srv__tool",
            request_authority_json=None, created_at=same_dt,
        ))
        db.commit()

        count = task_scheduler.backfill_legacy_task_authority(db)
        assert count == 2
        for tid in ("t-null-same", "t-snap-same"):
            t = db.get(core_db.ScheduledTask, tid)
            auth = restore_task_authority(t.request_authority_json, t.prompt, t.task_type, t.action, owner=t.owner)
            assert auth.owner_is_current() is True
        for tid in ("t-stale-recreated", "t-nonadmin-mcp"):
            t = db.get(core_db.ScheduledTask, tid)
            auth = restore_task_authority(t.request_authority_json, t.prompt, t.task_type, t.action, owner=t.owner)
            assert auth.owner_is_current() is False
    finally:
        db.close()
