"""A reminder whose time cannot be read would never ring, so it must not be reported as saved."""
import json
import uuid

import pytest

from core.database import Note, SessionLocal, init_db
from src.tools.notes import do_manage_notes


@pytest.fixture
def owner():
    init_db()
    return f"user-{uuid.uuid4().hex}"


def saved(owner):
    with SessionLocal() as db:
        return [(note.title, note.due_date) for note in db.query(Note).filter(Note.owner == owner)]


async def notes(owner, **args):
    return await do_manage_notes(json.dumps(args), owner=owner)


async def test_an_unreadable_time_is_not_saved(owner):
    result = await notes(owner, action="add", title="Buy milk", due_date="when the shop opens")
    assert result["exit_code"] == 1 and "YYYY-MM-DD HH:MM" in result["error"]
    assert saved(owner) == []


async def test_a_remark_after_the_time_is_left_out(owner):
    result = await notes(owner, action="add", title="Buy milk", due_date="2030-01-02 09:00 AM (local time)")
    assert "error" not in result
    [(_, due)] = saved(owner)
    assert due.startswith("2030-01-02T09:00:00")


async def test_an_update_keeps_the_old_time_and_text(owner):
    note_id = (await notes(owner, action="add", title="Buy milk", due_date="2030-01-02 09:00"))["note_id"]
    before = saved(owner)
    result = await notes(owner, action="update", id=note_id, title="Buy bread", due_date="when the shop opens")
    assert result["exit_code"] == 1 and "Nothing was saved" in result["error"]
    assert saved(owner) == before
    assert "error" not in await notes(owner, action="update", id=note_id, due_date="")
    assert not saved(owner)[0][1]
