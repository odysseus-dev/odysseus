"""Real account lifecycle state for fenced background-work tests.

Installs a temporary AuthManager as the process default and an ORM database
whose mailboxes have explicit owners. Nothing is mocked: the fences under test
read the same AuthManager and EmailAccount rows as production.
"""
from __future__ import annotations

from types import SimpleNamespace


def install_account_lifecycle(tmp_path, monkeypatch, *, users=("alice",), mailboxes=None, admin="admin"):
    import core.auth as auth_module
    import core.database as cdb
    import routes.calendar_routes as calendar_routes
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setenv("AUTH_ENABLED", "true")
    engine = create_engine(f"sqlite:///{tmp_path / 'calendar.db'}")
    cdb.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", factory)
    monkeypatch.setattr(calendar_routes, "SessionLocal", factory)

    manager = auth_module.AuthManager(str(tmp_path / "auth.json"))
    assert manager.create_user(admin, "admin-password-1", is_admin=True)
    for name in users:
        assert manager.create_user(name, f"{name}-password-1")
    monkeypatch.setattr(auth_module, "_DEFAULT_AUTH_MANAGER", manager)

    with factory() as db:
        for account_id, owner in (mailboxes or {}).items():
            db.add(cdb.EmailAccount(id=account_id, owner=owner, name=account_id))
        db.commit()
    return SimpleNamespace(manager=manager, factory=factory, engine=engine, admin=admin)
