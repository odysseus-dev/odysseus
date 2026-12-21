"""Public database diagnostics, including the legacy src.database facade."""

from pathlib import Path

import pytest
from sqlalchemy import null

from tests.helpers.database import isolated_session_database


def test_stats_count_all_rows_but_only_explicit_archive_states(tmp_path):
    with isolated_session_database(tmp_path) as (_, database):
        import src.database as legacy

        assert legacy.get_session_stats is database.get_session_stats
        assert legacy.get_detailed_stats is database.get_detailed_stats
        assert database.get_session_stats() == {
            "total_sessions": 0, "active_sessions": 0, "archived_sessions": 0,
            "total_messages": 0, "total_memories": 0,
        }

        with database.get_db_session() as db:
            for name, archived in (("a", False), ("b", False), ("old", True), ("legacy", null())):
                db.add(database.Session(
                    id=name, name=name, endpoint_url="http://fixture.invalid",
                    model="fixture", archived=archived,
                ))
            for i in range(3):
                db.add(database.ChatMessage(id=str(i), session_id="old", role="user", content="hi"))
            db.add_all([database.Memory(id=str(i), text="fact") for i in range(5)])

        expected = {
            "total_sessions": 4, "active_sessions": 2, "archived_sessions": 1,
            "total_messages": 3, "total_memories": 5,
        }
        assert legacy.get_session_stats() == expected
        size = Path(database.engine.url.database).stat().st_size
        assert database.get_detailed_stats() == {
            **expected, "database_size_mb": round(size / 1024**2, 2),
        }


@pytest.mark.parametrize("url, expected", [
    ("sqlite:///fixture.db", 1.24),
    ("sqlite:///missing.db", 0.0),
    ("postgresql://fixture.invalid/db", 0.0),
])
def test_detailed_stats_use_current_url_and_extend_counts(tmp_path, monkeypatch, url, expected):
    import core.database as database

    monkeypatch.chdir(tmp_path)
    with (tmp_path / "fixture.db").open("wb") as file:
        file.truncate(1_300_000)
    counts = {"total_sessions": 7}
    monkeypatch.setattr(database, "get_session_stats", lambda: counts)
    monkeypatch.setattr(database, "DATABASE_URL", url)

    assert database.get_detailed_stats() is counts
    assert counts == {"total_sessions": 7, "database_size_mb": expected}


def test_detailed_stats_propagate_database_errors(monkeypatch):
    import core.database as database

    def unavailable():
        raise RuntimeError("session unavailable")

    monkeypatch.setattr(database, "SessionLocal", unavailable)
    with pytest.raises(RuntimeError, match="session unavailable"):
        database.get_detailed_stats()
