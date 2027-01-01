"""A reminder names its time on the user's clock, in the chat and when it rings."""
import json
import sys
import uuid

import pytest

from tests.helpers.import_state import clear_fake_database_modules
from tests.helpers.sqlite_db import make_temp_sqlite

clear_fake_database_modules()

import core.database as cdb
from backend.agent import compact_responses
from src import clean_agent_preview, user_time

_TS, _ENGINE, _TMPDB = make_temp_sqlite(cdb.Base.metadata)


@pytest.fixture(autouse=True)
def _user_in_tokyo(monkeypatch):
    monkeypatch.setitem(sys.modules, "core.database", cdb)
    monkeypatch.setattr(sys.modules["core"], "database", cdb, raising=False)
    monkeypatch.setattr(cdb, "SessionLocal", _TS)
    user_time.set_user_timezone("Asia/Tokyo", 540)
    yield
    user_time.clear_user_time_context()


async def _remind(owner, **fields):
    from src.tool_implementations import do_manage_calendar
    return await do_manage_calendar(json.dumps({
        "action": "create_event", "summary": "Water the plants", "reminder_minutes": 0, **fields}), owner=owner)


async def test_the_ringing_text_uses_the_users_clock():
    owner = f"user-{uuid.uuid4().hex}"
    result = await _remind(owner, local_start={"date": "2030-01-01", "time": "21:56"})
    assert result["dtstart"] == "2030-01-01T12:56:00Z"
    with _TS() as db:
        note = db.query(cdb.Note).filter(cdb.Note.owner == owner).one()
        assert note.due_date == "2030-01-01T12:56:00Z"
        assert "21:56" in note.content and "12:56" not in note.content


@pytest.mark.parametrize("module", [clean_agent_preview, compact_responses])
@pytest.mark.parametrize("tool", ["manage_calendar", "manage_tasks"])
async def test_the_model_reads_one_time(module, tool):
    result = await _remind(f"user-{uuid.uuid4().hex}", local_start={"date": "2030-01-01", "time": "21:56"})
    text = str(module.preview_tool_result_text(result, tool, {"action": "create"}))
    assert "21:56" in text and "12:56" not in text


@pytest.mark.parametrize("minutes, rings", [(0, "21:56"), (15, "21:41")])
async def test_the_model_reads_when_the_reminder_rings(minutes, rings):
    from src.tools.calendar import calendar_result_for_model
    result = await _remind(f"user-{uuid.uuid4().hex}", local_start={"date": "2030-01-01", "time": "21:56"},
                           reminder_minutes=minutes)
    shown = calendar_result_for_model(result)
    assert shown["reminder"].startswith(f"Rings Tuesday 2030-01-01 {rings}, ") and "reminder_minutes" not in shown
    assert ("no earlier notification" in shown["reminder"]) is (minutes == 0)
