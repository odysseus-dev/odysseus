"""Tasks made in the Tasks panel keep the user's time zone."""

import json
import subprocess
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import core.database as database
from routes.task import task_routes

ROOT = Path(__file__).resolve().parents[1]
TOKYO = ZoneInfo("Asia/Tokyo")
ALICE = SimpleNamespace(state=SimpleNamespace(current_user="alice"), headers={}, client=None, cookies={})


@pytest.fixture
def panel(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'tasks.db'}", connect_args={"check_same_thread": False})
    database.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(task_routes, "SessionLocal", session)
    router = task_routes.setup_task_routes(MagicMock())

    def endpoint(method, path):
        return next(r.endpoint for r in router.routes if r.path == path and method in r.methods)

    def saved(task_id):
        with session() as db:
            return db.get(database.ScheduledTask, task_id)

    return endpoint("POST", "/api/tasks"), endpoint("PUT", "/api/tasks/{task_id}"), saved


def local(task):
    return task.next_run.replace(tzinfo=timezone.utc).astimezone(TOKYO).strftime("%A %H:%M")


def weekly(**extra):
    return task_routes.TaskCreate(
        name="Joke", prompt="Tell a joke", schedule="weekly", scheduled_day=0, scheduled_time="08:00", **extra)


async def test_monday_morning_is_monday_morning_where_the_user_is(panel):
    create, _, saved = panel
    made = await create(ALICE, weekly(timezone="Asia/Tokyo"))
    task = saved(made["id"])
    assert (task.timezone, local(task)) == ("Asia/Tokyo", "Monday 08:00")


async def test_a_task_without_a_zone_stays_in_utc_until_it_is_edited(panel):
    create, update, saved = panel
    made = await create(ALICE, weekly())
    assert saved(made["id"]).timezone is None and saved(made["id"]).next_run.strftime("%A %H") == "Monday 08"
    await update(ALICE, made["id"], task_routes.TaskUpdate(
        schedule="weekly", scheduled_day=0, scheduled_time="08:00", timezone="Asia/Tokyo"))
    assert local(saved(made["id"])) == "Monday 08:00"


async def test_an_unknown_zone_is_refused(panel):
    create, _, _ = panel
    with pytest.raises(HTTPException) as refused:
        await create(ALICE, weekly(timezone="Mars/Base"))
    assert refused.value.status_code == 400


@pytest.mark.parametrize("zone, shown", [
    ("Asia/Tokyo", "Daily at 08:00"),
    ("Europe/Paris", "Daily at 08:00 (Europe/Paris)"),
])
def test_the_list_names_a_zone_only_when_it_is_not_the_users(zone, shown):
    source = (ROOT / "static/js/tasks.js").read_text(encoding="utf-8")
    code = source[source.index("function _scheduleLabel("):source.index("function _utcTimeToLocal(")]
    task = json.dumps({"schedule": "daily", "scheduled_time": "08:00", "timezone": zone})
    script = f"process.env.TZ = 'Asia/Tokyo';\n{code}\nconsole.log(_scheduleLabel({task}));"
    done = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == shown
