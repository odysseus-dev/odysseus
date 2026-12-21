import os
import subprocess
import sys
import types

import pytest

sqlalchemy = pytest.importorskip("sqlalchemy")
if not isinstance(sqlalchemy, types.ModuleType):
    pytest.skip("sqlalchemy is stubbed in this environment", allow_module_level=True)

from core.database import ChatMessage, DocumentVersion, Session, TaskRun, UserToolData, utcnow_naive


def test_utcnow_naive_returns_naive_utc_datetime():
    now = utcnow_naive()

    assert now.tzinfo is None
    assert abs((now - utcnow_naive()).total_seconds()) < 2


def test_database_timestamp_defaults_use_utcnow_naive():
    defaults = (
        Session.created_at.default.arg,
        Session.updated_at.default.arg,
        Session.updated_at.onupdate.arg,
        ChatMessage.timestamp.default.arg,
        DocumentVersion.created_at.default.arg,
        UserToolData.created_at.default.arg,
        UserToolData.updated_at.default.arg,
        UserToolData.updated_at.onupdate.arg,
        TaskRun.started_at.default.arg,
    )

    for fn in defaults:
        assert fn.__name__ == "utcnow_naive"


def test_session_incarnation_survives_startup_upgrade(tmp_path):
    env = {
        **os.environ,
        "DATABASE_URL": "sqlite:///" + str(tmp_path / "sessions.db"),
        "ODYSSEUS_DATA_DIR": str(tmp_path),
    }
    probe = """
from core.database import Session, SessionLocal, engine, init_db

init_db()
with SessionLocal() as db:
    db.add(Session(id="legacy", name="Existing", endpoint_url="http://fixture.invalid", model="fixture"))
    db.commit()
with engine.begin() as connection:
    connection.exec_driver_sql("ALTER TABLE sessions DROP COLUMN incarnation")

init_db()
with SessionLocal() as db:
    old = db.get(Session, "legacy")
    assert old.name == "Existing" and old.incarnation is None
    db.add(Session(id="new", name="New", endpoint_url="http://fixture.invalid", model="fixture"))
    db.commit()
    identity = db.get(Session, "new").incarnation
    assert len(identity) == 32

init_db()
with SessionLocal() as db:
    assert db.get(Session, "legacy").incarnation is None
    assert db.get(Session, "new").incarnation == identity
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", probe], env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
