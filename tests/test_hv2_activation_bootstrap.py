"""Activation import owns its SQLite domain before migration writes."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def activation_env(root):
    data = root / "data"
    (data / "effects").mkdir(parents=True)
    return {
        **os.environ,
        "ODYSSEUS_BROWSER_AUTO_INSTALL": "0",
        "ODYSSEUS_DATA_DIR": str(data),
        "DATABASE_URL": f"sqlite:///{data / 'app.db'}",
        "ODYSSEUS_HV2_ACTIVATE": "1",
        "ODYSSEUS_CANONICAL_ENGINE_CANDIDATE": "1",
        "ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED": "1",
        "AUTH_ENABLED": "true",
        "LOCALHOST_BYPASS": "false",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def import_database(env):
    return subprocess.run(
        [sys.executable, "-B", "-c", "import core.database as d; assert d.hv2_bootstrap_ownership.check()"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
    )


def test_invalid_activation_cannot_create_database(tmp_path):
    env = activation_env(tmp_path)
    env["ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED"] = "0"
    result = import_database(env)
    assert result.returncode != 0
    assert "canonical, policy and authenticated" in result.stderr
    assert not (tmp_path / "data" / "app.db").exists()


def test_native_http_requires_valid_explicit_activation_before_database_write(tmp_path):
    env = activation_env(tmp_path)
    env["ODYSSEUS_HV2_NATIVE_HTTP"] = "1"
    env["ODYSSEUS_HV2_ACTIVATE"] = "0"
    result = import_database(env)
    assert result.returncode != 0
    assert "Native HTTP serving requires explicit Harness V2 activation" in result.stderr
    assert not (tmp_path / "data" / "app.db").exists()

    env["ODYSSEUS_HV2_ACTIVATE"] = "1"
    env["ODYSSEUS_HV2_NATIVE_HTTP"] = "invalid"
    result = import_database(env)
    assert result.returncode != 0
    assert "Native HTTP serving requires explicit Harness V2 activation" in result.stderr
    assert not (tmp_path / "data" / "app.db").exists()


def test_competing_import_cannot_migrate_owned_database(tmp_path):
    env = activation_env(tmp_path)
    owner = subprocess.Popen(
        [sys.executable, "-B", "-c",
         "import core.database as d; print('READY', flush=True); input()"],
        cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    try:
        assert owner.stdout.readline().strip() == "READY"
        database = tmp_path / "data" / "app.db"
        before = database.read_bytes()
        contender = import_database(env)
        assert contender.returncode != 0
        assert "already held" in contender.stderr
        assert database.read_bytes() == before
    finally:
        owner.communicate("\n", timeout=30)
    assert owner.returncode == 0
    assert import_database(env).returncode == 0


def test_owned_bootstrap_excludes_restore_until_process_exit(tmp_path):
    env = activation_env(tmp_path)
    owner = subprocess.Popen(
        [sys.executable, "-B", "-c",
         "import core.database; print('READY', flush=True); input()"],
        cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    code = """
from pathlib import Path
from src.agent_runtime.durability.ownership import exclude_live_restore
with exclude_live_restore(Path(__import__('os').environ['ODYSSEUS_DATA_DIR']).parent):
    print('RESTORE_FENCE_ACQUIRED')
"""
    try:
        assert owner.stdout.readline().strip() == "READY"
        blocked = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                                 env=env, capture_output=True, text=True, timeout=30)
        assert blocked.returncode != 0
        assert "RESTORE_FENCE_ACQUIRED" not in blocked.stdout
    finally:
        owner.communicate("\n", timeout=30)
    assert owner.returncode == 0
    allowed = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                             env=env, capture_output=True, text=True, timeout=30)
    assert allowed.returncode == 0, allowed.stderr
    assert allowed.stdout.strip() == "RESTORE_FENCE_ACQUIRED"


def test_forced_owner_exit_releases_domain_for_recovery(tmp_path):
    env = activation_env(tmp_path)
    owner = subprocess.Popen(
        [sys.executable, "-B", "-c",
         "import core.database; print('READY', flush=True); input()"],
        cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    try:
        assert owner.stdout.readline().strip() == "READY"
        assert import_database(env).returncode != 0
    finally:
        owner.kill()
        owner.communicate(timeout=30)
    assert import_database(env).returncode == 0


def test_fresh_activation_initializes_and_repeated_import_is_idempotent(tmp_path):
    env = activation_env(tmp_path)
    assert import_database(env).returncode == 0
    assert (tmp_path / "data" / "app.db").is_file()
    assert import_database(env).returncode == 0


def test_actual_application_lifespan_uses_import_owned_domain(tmp_path):
    env = activation_env(tmp_path)
    env["CHROMADB_PORT"] = "59999"
    code = """
import asyncio
from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)
import app
from src import llm_core
from core.database import hv2_bootstrap_ownership
async def main():
    assert hv2_bootstrap_ownership.check()
    assert app.app.state._hv2_effective_config['startup_owned'] is True
    assert app.app.state._hv2_effective_config['canonical_ingress'] is True
    async with app.app.router.lifespan_context(app.app):
        native = app.app.state._native_arbitration
        assert native.binding.store.ownership is hv2_bootstrap_ownership
        client = llm_core._get_http_client()
        assert not client.is_closed
    assert client.is_closed
asyncio.run(main())
"""
    result = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_failed_application_startup_drains_native_workers_and_client(tmp_path):
    env = activation_env(tmp_path)
    env["CHROMADB_PORT"] = "59999"
    code = """
import asyncio
import threading
from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)
import app
from src import llm_core
async def broken_startup():
    global client
    client = llm_core._get_http_client()
    raise RuntimeError('startup probe failure')
app._startup_event = broken_startup
async def main():
    try:
        async with app.app.router.lifespan_context(app.app):
            raise AssertionError('startup unexpectedly succeeded')
    except RuntimeError as error:
        assert str(error) == 'startup probe failure'
    assert client.is_closed
    assert not [t for t in threading.enumerate() if t.name.startswith('hv2-native-caller-')]
asyncio.run(main())
"""
    result = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_existing_session_and_message_survive_activation_upgrade(tmp_path):
    env = activation_env(tmp_path)
    legacy = dict(env)
    for key in ("ODYSSEUS_HV2_ACTIVATE", "ODYSSEUS_CANONICAL_ENGINE_CANDIDATE",
                "ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED"):
        legacy.pop(key)
    result = subprocess.run([sys.executable, "-B", "-c", "import core.database"],
                            cwd=ROOT, env=legacy, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    database = tmp_path / "data" / "app.db"
    with sqlite3.connect(database) as connection:
        connection.execute("INSERT INTO sessions(id,owner,name,endpoint_url,model,is_incognito) "
                           "VALUES(?,?,?,?,?,?)",
                           ("legacy-session", "alice", "Keep me", "http://inert", "fixture", False))
        connection.execute("INSERT INTO chat_messages(id,session_id,role,content) VALUES(?,?,?,?)",
                           ("legacy-message", "legacy-session", "user", "Preserved"))
        connection.commit()
    assert import_database(env).returncode == 0
    # The application schema is initialized on import. Durable execution
    # tables are initialized by the owned lifecycle during lifespan startup.
    with sqlite3.connect(database) as connection:
        assert not connection.execute(
            "SELECT name FROM sqlite_master WHERE name='b2_executions'").fetchone()
    code = """
import asyncio
from pathlib import Path
import core.database as db
from src.agent_runtime.native_lifecycle import NativeArbitrationConfig, NativeArbitrationLifecycle
from src.agent_runtime.resource_arbitration import ArbitrationLimits
async def main():
    native = NativeArbitrationLifecycle.start(NativeArbitrationConfig(
        Path(db.engine.url.database).parent / 'effects', ArbitrationLimits(2, 2, 1, 1), 1000))
    assert native.binding.store.ownership is db.hv2_bootstrap_ownership
    assert await native.drain(5) == 0
asyncio.run(main())
"""
    started = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT,
                             env=env, capture_output=True, text=True, timeout=30)
    assert started.returncode == 0, started.stdout + started.stderr
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT owner,name FROM sessions WHERE id='legacy-session'").fetchone() == ("alice", "Keep me")
        assert connection.execute("SELECT content FROM chat_messages WHERE id='legacy-message'").fetchone() == ("Preserved",)
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='b2_executions'").fetchone() is not None
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='tool_policy_state'").fetchone() is not None
    assert import_database(env).returncode == 0
    legacy_restart = subprocess.run([sys.executable, "-B", "-c", "import core.database"],
                                    cwd=ROOT, env=legacy, capture_output=True, text=True, timeout=30)
    assert legacy_restart.returncode == 0, legacy_restart.stderr
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT content FROM chat_messages WHERE id='legacy-message'").fetchone() == ("Preserved",)
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='b2_executions'").fetchone() is not None
