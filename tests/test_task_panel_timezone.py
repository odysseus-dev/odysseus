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


def _tasks_js_time_helpers() -> str:
    source = (ROOT / "static/js/tasks.js").read_text(encoding="utf-8")
    start = source.index("function _scheduleLabel(")
    end = source.index("function _localTimeToUtc(")
    end = source.index("}", end) + 1
    return source[start:end]


@pytest.mark.parametrize("tz, utc_day, utc_time, expected_day, expected_time, expected_day_name", [
    ("Asia/Tokyo", 0, "23:00", 1, "08:00", "Tuesday"),
    ("America/New_York", 0, "01:00", 6, "20:00", "Sunday"),
])
def test_legacy_utc_weekly_task_shifts_day_across_midnight_without_24h_drift(
    tz, utc_day, utc_time, expected_day, expected_time, expected_day_name,
):
    from datetime import datetime
    from src.task_scheduler import compute_next_run

    code = _tasks_js_time_helpers()
    # Freeze Date to 2027-01-02T12:00:00Z so DST matches the reference datetime below.
    script = (
        f"process.env.TZ = {json.dumps(tz)};\n"
        "const RealDate = Date;\n"
        "class FixedDate extends RealDate { constructor(...a) { super(...(a.length ? a : [Date.UTC(2027, 0, 2, 12, 0, 0)])); } }\n"
        "globalThis.Date = FixedDate;\n"
        "const DAYS_OF_WEEK = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];\n"
        "const ordinalSuffix = (n) => (n % 10 === 1 && n % 100 !== 11 ? 'st' : n % 10 === 2 && n % 100 !== 12 ? 'nd' : n % 10 === 3 && n % 100 !== 13 ? 'rd' : 'th');\n"
        + code
        + f"""
const task = {{ schedule: 'weekly', scheduled_day: {utc_day}, scheduled_time: {json.dumps(utc_time)}, timezone: null }};
const parts = _utcTimeToLocalParts(task.scheduled_time);
const initDay = _shiftScheduleDay('weekly', task.scheduled_day, parts.dayDelta);
const initTime = String(parts.hours).padStart(2, '0') + ':' + String(parts.minutes).padStart(2, '0');
const label = _scheduleLabel(task);
const back = _localTimeToUtcParts(initTime);
const actionRoundTripDay = _shiftScheduleDay('weekly', initDay, back.dayDelta);
console.log(JSON.stringify({{ initDay, initTime, label, backTime: back.time, actionRoundTripDay }}));
"""
    )
    done = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["initDay"] == expected_day
    assert out["initTime"] == expected_time
    assert out["label"].startswith(f"Weekly on {expected_day_name} at ")
    assert out["backTime"] == utc_time
    assert out["actionRoundTripDay"] == utc_day

    # Verify the saved local schedule computes the exact same UTC instant as the original UTC schedule.
    ref = datetime(2027, 1, 2, 12, 0, 0)
    orig_next = compute_next_run("weekly", utc_time, utc_day, None, after=ref, tz_name=None)
    saved_next = compute_next_run("weekly", out["initTime"], out["initDay"], None, after=ref, tz_name=tz)
    assert saved_next == orig_next


@pytest.mark.parametrize("tz, utc_day, utc_time, expected_day", [
    ("Asia/Tokyo", 15, "23:00", 16),
    ("Asia/Tokyo", 31, "23:00", 1),
    ("America/New_York", 15, "01:00", 14),
    ("America/New_York", 1, "01:00", 31),
])
def test_legacy_utc_monthly_task_shifts_day_across_midnight(tz, utc_day, utc_time, expected_day):
    code = _tasks_js_time_helpers()
    script = (
        f"process.env.TZ = {json.dumps(tz)};\n"
        "const RealDate = Date;\n"
        "class FixedDate extends RealDate { constructor(...a) { super(...(a.length ? a : [Date.UTC(2027, 0, 2, 12, 0, 0)])); } }\n"
        "globalThis.Date = FixedDate;\n"
        + code
        + f"""
const parts = _utcTimeToLocalParts({json.dumps(utc_time)});
console.log(_shiftScheduleDay('monthly', {utc_day}, parts.dayDelta));
"""
    )
    done = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert int(done.stdout.strip()) == expected_day


@pytest.mark.asyncio
async def test_execute_llm_task_isolates_and_restores_user_time_context(monkeypatch):
    from src.task_scheduler import TaskScheduler
    from src.user_time import (
        clear_user_time_context, get_user_tz_name, get_user_tz_offset, set_user_timezone, user_timezone,
    )

    seen = []
    scheduler = TaskScheduler(None)

    async def fake_loop(endpoint_url, model, task, session_id, **kwargs):
        seen.append((task.id, get_user_tz_name(), get_user_tz_offset(), str(user_timezone())))
        if task.id == "t-boom":
            raise RuntimeError("boom")
        return "ok"

    monkeypatch.setattr(scheduler, "_run_agent_loop", fake_loop)
    monkeypatch.setattr("src.task_scheduler._resolve_task_timezone", lambda db, task: task.timezone)
    monkeypatch.setattr("src.model_policy.require_model_allowed_for_owner", lambda owner, model: None)
    monkeypatch.setattr("src.endpoint_resolver.resolve_owner_registered_endpoint", lambda db, url, owner: None)
    monkeypatch.setattr("src.tool_index.get_tool_index", lambda: None)
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: default)

    set_user_timezone("America/New_York", -300)
    try:
        def _task(tid, tz):
            return SimpleNamespace(
                id=tid, name=tid, owner="alice", prompt="hi", session_id="s",
                endpoint_url="http://ep/v1", model="m",
                crew_member_id=None, character_id=None, timezone=tz,
                schedule="daily", trigger_type="schedule",
            )

        await scheduler._execute_llm_task(_task("t-utc", None), db=None)
        assert get_user_tz_name() == "America/New_York"
        assert get_user_tz_offset() == -300

        await scheduler._execute_llm_task(_task("t-tokyo", "Asia/Tokyo"), db=None)
        assert get_user_tz_name() == "America/New_York"
        assert get_user_tz_offset() == -300

        with pytest.raises(RuntimeError, match="boom"):
            await scheduler._execute_llm_task(_task("t-boom", "Europe/Paris"), db=None)
        assert get_user_tz_name() == "America/New_York"
        assert get_user_tz_offset() == -300

        assert seen == [
            ("t-utc", "UTC", None, "UTC"),
            ("t-tokyo", "Asia/Tokyo", None, "Asia/Tokyo"),
            ("t-boom", "Europe/Paris", None, "Europe/Paris"),
        ]
    finally:
        clear_user_time_context()
