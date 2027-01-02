"""System-domain tool implementations.

Extracted from tool_implementations.py as part of slice 1 (#4082/#4071).
Holds the skills/tasks tools plus the generic API bridges (api_call, app_api).
The admin manage_* tools (endpoints, mcp, webhooks, tokens, settings) live in
``src.agent_tools.admin_tools`` after the upstream registry migration (#3629);
``src.tool_implementations`` re-exports both sets for backward compatibility.
"""
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from src.tools._common import _parse_tool_args

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Skills management tool
# ---------------------------------------------------------------------------

async def do_manage_skills(content: str, owner: Optional[str] = None) -> Dict:
    """Handle manage_skills tool calls.

    SKILL.md-backed CRUD with progressive disclosure (Hermes-style). Actions:

      list / index               — Level 0: name + description summary.
      view {name}                — Level 1: full SKILL.md.
      view_ref {name, path}      — Level 2: a sub-file under the skill dir.
      add  {name, description, when_to_use, procedure[], pitfalls[],
            verification[], tags[], category, status}
                                 — Create a new skill (draft by default).
      patch {name, old_string, new_string}
                                 — Token-efficient surgical edit on the
                                   raw SKILL.md text. Fails on ambiguous
                                   `old_string` (multiple matches).
      edit  {name, content}      — Replace the entire SKILL.md.
      publish {name}             — Flip status: draft -> published.
      delete {name}              — Remove the skill directory.
      search {query}             — Relevance match on published skills.
    """
    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}

    action = (args.get("action") or "").strip().lower()
    if not action:
        return {"error": "action is required (list|view|view_ref|add|edit|patch|publish|delete|search)", "exit_code": 1}
    from services.memory.skills import SkillsManager
    from services.memory.skill_format import Skill, slugify
    from src.constants import DATA_DIR
    sm = SkillsManager(DATA_DIR)

    # Accept legacy `skill_id` as an alias for `name`.
    name = (args.get("name") or args.get("skill_id") or "").strip()

    if action in ("list", "index"):
        all_skills = sm.load(owner=owner)
        if not all_skills:
            return {"results": "No skills yet. Create one with action='add'."}
        published = [s for s in all_skills if s.get("status") == "published"]
        drafts = [s for s in all_skills if s.get("status") == "draft"]
        lines = []
        if published:
            lines.append("## Published")
            for s in sorted(published, key=lambda x: x["name"]):
                lines.append(f"- **{s['name']}** ({s.get('category','general')}): {s.get('description','')}")
        if drafts:
            lines.append("\n## Drafts")
            for s in sorted(drafts, key=lambda x: x["name"]):
                lines.append(f"- **{s['name']}** [draft]: {s.get('description','')}")
        return {"results": "\n".join(lines) if lines else "No skills yet."}

    if action == "view":
        if not name:
            return {"error": "name is required for view", "exit_code": 1}
        if args.get("path"):
            return {"error": "view reads SKILL.md only; use view_ref with name and path to read a supporting file.", "exit_code": 1}
        md = sm.read_skill_md(name, owner=owner)
        if md is None:
            return {"error": f"Skill {name!r} not found", "exit_code": 1}
        sm.record_use(name, owner=owner)
        return {"results": md}

    if action == "view_ref":
        if not name:
            return {"error": "name is required for view_ref", "exit_code": 1}
        ref = (args.get("path") or "").strip()
        if not ref:
            return {"error": "path is required for view_ref", "exit_code": 1}
        text = sm.read_skill_reference(name, ref, owner=owner)
        if text is None:
            return {"error": f"Reference {ref!r} not found under {name!r}", "exit_code": 1}
        return {"results": text}

    if action == "add":
        if not name:
            return {
                "error": "name is required for add. Provide the exact slug the user should see, then report the returned name.",
                "exit_code": 1,
            }
        proc = args.get("procedure")
        if proc is None:
            proc = args.get("steps") or []
        if not proc and not args.get("body_extra") and not args.get("solution"):
            return {"error": "procedure (or solution body) is required", "exit_code": 1}
        # Newly learned procedures are always audited before they are allowed
        # into chat context. The automatic audit promotes passing skills.
        _status_arg = args.get("status")
        if not _status_arg:
            _status_arg = "draft"
        entry = sm.add_skill(
            name=args.get("name"),
            description=(args.get("description") or args.get("title") or "").strip(),
            category=args.get("category") or "general",
            tags=args.get("tags") or [],
            platforms=args.get("platforms") or [],
            requires_toolsets=args.get("requires_toolsets") or [],
            fallback_for_toolsets=args.get("fallback_for_toolsets") or [],
            when_to_use=(args.get("when_to_use") if args.get("when_to_use") is not None
                         else args.get("problem", "")),
            procedure=proc,
            pitfalls=args.get("pitfalls") or [],
            verification=args.get("verification") or [],
            status=_status_arg,
            version=args.get("version") or "1.0.0",
            confidence=args.get("confidence", 0.8),
            source=args.get("source", "learned"),
            teacher_model=args.get("teacher_model"),
            owner=owner,
            title=args.get("title", ""),
            problem=args.get("problem", ""),
            solution=args.get("solution", ""),
            steps=args.get("steps") or [],
        )
        if entry.get("_deduped"):
            return {"results": (
                f"A near-identical skill already exists: `{entry['name']}` — not creating "
                f"a duplicate. View or edit it with action='view', name='{entry['name']}'."
            )}
        try:
            from src.event_bus import fire_event
            fire_event("skill_added", owner)
        except Exception:
            logger.debug("skill_added event dispatch failed", exc_info=True)
        verify_hint = ""
        if entry.get("status") == "draft":
            verify_hint = (
                "\n\nThis skill is a DRAFT. Run through the procedure once to verify, "
                f"then publish with action='publish', name='{entry['name']}'."
            )
        return {"results": f"Created skill `{entry['name']}` — {entry.get('description','')}{verify_hint}"}

    if action == "edit":
        if not name:
            return {"error": "name is required for edit", "exit_code": 1}
        new_content = args.get("content")
        if not isinstance(new_content, str) or not new_content.strip():
            metadata_updates = {
                key: args[key] for key in (
                    "description", "category", "when_to_use", "version", "confidence",
                    "tags", "platforms", "requires_toolsets", "fallback_for_toolsets",
                    "procedure", "pitfalls", "verification",
                ) if key in args
            }
            if not metadata_updates:
                return {"error": "content (full SKILL.md) or an editable metadata field is required for edit", "exit_code": 1}
            ok = sm.update_skill(name, metadata_updates, owner=owner)
            return {"results": f"Edited skill `{name}`."} if ok else {"error": "Skill not found or update failed", "exit_code": 1}
        try:
            sk_new = Skill.from_markdown(new_content)
        except Exception as e:
            return {"error": f"Could not parse content as SKILL.md: {e}", "exit_code": 1}
        sk_new.name = slugify(sk_new.name or name)
        existing = sm.load(owner=owner)
        match = next((s for s in existing if s.get("name") == name), None)
        if not match:
            return {"error": f"Skill {name!r} not found", "exit_code": 1}
        if not sk_new.owner:
            sk_new.owner = match.get("owner") or owner
        ok = sm.update_skill(name, _skill_dump(sk_new), owner=owner)
        return {"results": f"Edited skill `{sk_new.name}`."} if ok else {"error": "Update failed", "exit_code": 1}

    if action == "patch":
        if not name:
            return {"error": "name is required for patch", "exit_code": 1}
        old = args.get("old_string")
        new_str = args.get("new_string", "")
        if not isinstance(old, str) or not old:
            return {"error": "old_string is required and must be non-empty", "exit_code": 1}
        if not isinstance(new_str, str):
            return {"error": "new_string must be a string; use an empty string to remove text", "exit_code": 1}
        md = sm.read_skill_md(name, owner=owner)
        if md is None:
            return {"error": f"Skill {name!r} not found", "exit_code": 1}
        count = md.count(old)
        if count == 0:
            return {"error": "old_string not found in SKILL.md", "exit_code": 1}
        if count > 1:
            return {"error": f"old_string is ambiguous (appears {count} times). Make it more specific.", "exit_code": 1}
        new_md = md.replace(old, new_str, 1)
        try:
            sk_new = Skill.from_markdown(new_md)
        except Exception as e:
            return {"error": f"Patched content is not valid SKILL.md: {e}", "exit_code": 1}
        sk_new.name = slugify(sk_new.name or name)
        ok = sm.update_skill(name, _skill_dump(sk_new), owner=owner)
        return {"results": f"Patched skill `{sk_new.name}`."} if ok else {"error": "Patch update failed", "exit_code": 1}

    if action == "publish":
        if not name:
            return {"error": "name is required for publish", "exit_code": 1}
        all_skills = sm.load(owner=owner)
        match = next((s for s in all_skills if s.get("name") == name), None)
        if not match:
            return {"error": f"Skill {name!r} not found", "exit_code": 1}
        updates = {"status": "published"}
        if args.get("confidence") is not None:
            updates["confidence"] = max(0.0, min(1.0, float(args["confidence"])))
        if not sm.update_skill(name, updates, owner=owner):
            return {"error": "Skill could not be published; no update was saved.", "exit_code": 1}
        return {"results": f"Published `{name}`. Automatic use remains subject to skill audit and approval settings."}

    if action == "delete":
        if not name:
            return {"error": "name is required for delete", "exit_code": 1}
        ok = sm.delete_skill(name, owner=owner)
        return {"results": f"Deleted skill `{name}`."} if ok else {"error": f"Skill {name!r} not found", "exit_code": 1}

    if action == "search":
        query = (args.get("query") or "").strip()
        if not query:
            return {"error": "query is required for search", "exit_code": 1}
        results = sm.get_relevant_skills(query, sm.load(owner=owner), max_items=5)
        if not results:
            return {"results": "No matching skills found."}
        lines = []
        for sk in results:
            proc = sk.get("procedure") or sk.get("steps") or []
            steps_str = " → ".join(proc[:5])
            lines.append(f"**{sk['name']}**: {sk.get('description','')}\n  When: {sk.get('when_to_use','')}\n  Steps: {steps_str}")
        return {"results": "\n\n".join(lines)}

    return {
        "error": (
            f"Unknown action: {action!r}. "
            "Use one of: list, view, view_ref, add, edit, patch, publish, delete, search."
        ),
        "exit_code": 1,
    }


def _skill_dump(sk) -> Dict:
    """Translate a parsed Skill back into the kwargs `update_skill` expects."""
    return {
        "name": sk.name,
        "description": sk.description,
        "version": sk.version,
        "category": sk.category,
        "tags": sk.tags,
        "platforms": sk.platforms,
        "requires_toolsets": sk.requires_toolsets,
        "fallback_for_toolsets": sk.fallback_for_toolsets,
        "status": sk.status,
        "confidence": sk.confidence,
        "source": sk.source,
        "teacher_model": sk.teacher_model,
        "owner": sk.owner,
        "when_to_use": sk.when_to_use,
        "procedure": sk.procedure,
        "pitfalls": sk.pitfalls,
        "verification": sk.verification,
        "body_extra": sk.body_extra,
    }


# ---------------------------------------------------------------------------
# Task management tool
# ---------------------------------------------------------------------------

def _task_zone(name):
    """The named IANA zone for a task's times, or None when they are in UTC."""
    if not name:
        return None
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(str(name))
    except Exception as exc:
        raise ValueError(f"Unknown timezone {name!r}; use an IANA name such as Europe/Paris") from exc


def _next_run_text(next_run, zone):
    """When the task runs next, as the user reads the clock."""
    from datetime import timezone
    if not next_run:
        return ""
    if not zone:
        return f". Next run: {next_run.isoformat()}Z"
    local = next_run.replace(tzinfo=timezone.utc).astimezone(zone)
    return f". Next run: {local:%A %Y-%m-%d %H:%M} ({zone.key})"


_NO_TASK_DATE = (
    "scheduled_date is required for a one-off task. If the user named an event and no date, "
    "find it with manage_calendar action=list_events and query=<its name>, without start or end."
)


def _task_date_utc(value, zone=None):
    """Parse the one-off ISO datetime into the DB's naive UTC. With a zone it is that zone's clock time."""
    from datetime import datetime, timedelta, timezone
    if not isinstance(value, str) or not value.strip():
        raise ValueError(_NO_TASK_DATE)
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError("scheduled_date must be an ISO datetime") from exc
    if zone is not None and parsed.utcoffset() in (None, timedelta(0)):
        parsed = parsed.replace(tzinfo=zone)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _crosses_midnight(task, zone):
    """Whether a UTC schedule that names days falls on other days in this zone."""
    from datetime import datetime, timezone
    fields = (task.cron_expression or '').split() if task.schedule == 'cron' else []
    if task.schedule == 'cron':
        if len(fields) != 5 or fields[2:] == ['*', '*', '*']:
            return False
        if not (fields[0].isdigit() and fields[1].isdigit()):
            return True
        hour, minute = int(fields[1]), int(fields[0])
    elif task.schedule in ('weekly', 'monthly'):
        hour, minute = (int(part) for part in (task.scheduled_time or '09:00').split(':')[:2])
    else:
        return False
    utc = datetime.now(timezone.utc).replace(hour=hour, minute=minute)
    return utc.astimezone(zone).date() != utc.date()


def _task_structured_schedule(args, fallback_time=None):
    """Translate unambiguous day fields into the scheduler's legacy format."""
    if 'day_of_month' in args:
        day = args['day_of_month']
        if isinstance(day, bool) or not isinstance(day, int) or not 1 <= day <= 31:
            raise ValueError('day_of_month must be an integer from 1 to 31')
        if ('weekdays' in args or args.get('scheduled_day') is not None
                or args.get('cron_expression') or args.get('schedule') not in (None, 'monthly')
                or args.get('trigger_type', 'schedule') != 'schedule'):
            raise ValueError('day_of_month is only for monthly schedules; omit other day fields')
        return {**args, 'schedule': 'monthly', 'scheduled_day': day}
    if 'weekdays' not in args:
        return args
    days = args['weekdays']
    names = ('sunday', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday')
    if not isinstance(days, list) or not days or any(not isinstance(d, str) or d not in names for d in days):
        raise ValueError('weekdays must contain weekday names from monday through sunday')
    if args.get('cron_expression') or args.get('scheduled_day') is not None:
        raise ValueError('Use weekdays or cron_expression/scheduled_day, not both')
    if args.get('trigger_type', 'schedule') != 'schedule' or args.get('schedule') == 'once':
        raise ValueError('weekdays requires a recurring schedule trigger')
    from datetime import datetime
    clock = args.get('scheduled_time', fallback_time)
    try:
        parsed = datetime.strptime(clock, '%H:%M')
    except (TypeError, ValueError) as exc:
        raise ValueError('scheduled_time in HH:MM UTC is required with weekdays') from exc
    cron_days = ','.join(str(n) for n in sorted({names.index(d) for d in days}))
    return {**args, 'schedule': 'cron', 'scheduled_time': parsed.strftime('%H:%M'),
            'cron_expression': f'{parsed.minute} {parsed.hour} * * {cron_days}'}


def _admin_task_action_denied(owner: Optional[str], task_type: Optional[str], action_name: Optional[str],
                              output_target: Optional[str] = None) -> Optional[Dict]:
    """Apply the shared admin-only task-action policy to a tool call.

    ``POST /api/tasks`` and the scheduler both refuse ``run_local``,
    ``run_script``, ``ssh_command`` and ``cookbook_serve`` action tasks for
    owners without admin task privileges (``src.task_action_policy``).
    Those actions reach ``subprocess.run(shell=True)`` / SSH with no sandbox,
    so the model-facing tool must apply the same policy at create/edit/
    resume/run time instead of storing a task the scheduler will only pause
    later. The same holds for a result that goes out through an MCP server.
    Returns the tool error dict to hand back, or None when allowed.
    """
    from src.task_action_policy import admin_only_task_reason, owner_has_admin_task_privileges

    reason = admin_only_task_reason(task_type, action_name, output_target)
    if reason and not owner_has_admin_task_privileges(owner):
        return {"error": reason, "exit_code": 1}
    return None


def scheduled_task_names(owner: Optional[str] = None) -> Dict[str, str]:
    """Names by ID of the scheduled tasks that *owner* can run."""
    from core.database import ScheduledTask, SessionLocal
    with SessionLocal() as db:
        query = db.query(ScheduledTask.id, ScheduledTask.name)
        if owner:
            query = query.filter(ScheduledTask.owner == owner)
        return {str(task_id): str(name or "") for task_id, name in query}


async def do_manage_tasks(content: str, owner: Optional[str] = None) -> Dict:
    """Handle manage_tasks tool calls: CRUD on scheduled tasks."""
    import uuid as _uuid
    from core.database import SessionLocal, ScheduledTask
    from src.task_scheduler import _resolve_task_timezone, compute_next_run

    try:
        args = _parse_tool_args(content)
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}

    if not args.get("action") and any(args.get(k) is not None for k in ("task", "description", "schedule", "time", "day_of_week")):
        args["action"] = "create"
    if args.get("task") and not args.get("name"):
        args["name"] = args["task"]
    if args.get("task") and not args.get("prompt"):
        args["prompt"] = args["task"]
    action = args.get("action", "list")
    if args.get("description") and not args.get("prompt"):
        args["prompt"] = args["description"]
    if args.get("time") and not args.get("scheduled_time"):
        args["scheduled_time"] = args["time"]
    if args.get("day_of_week") is not None and args.get("scheduled_day") is None:
        day = str(args.get("day_of_week")).strip().lower()
        days = {
            "monday": 0, "mon": 0,
            "tuesday": 1, "tue": 1, "tues": 1,
            "wednesday": 2, "wed": 2,
            "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
            "friday": 4, "fri": 4,
            "saturday": 5, "sat": 5,
            "sunday": 6, "sun": 6,
        }
        if day in days:
            args["scheduled_day"] = days[day]
    db = SessionLocal()
    try:
        def _task_by_id_or_exact_name(required_for: str):
            task_id = args.get("task_id")
            if task_id:
                task = db.query(ScheduledTask).filter(ScheduledTask.id == task_id).first()
                if task:
                    return task, None

                try:
                    _uuid.UUID(str(task_id))
                    looks_like_uuid = True
                except (TypeError, ValueError):
                    looks_like_uuid = False
                if looks_like_uuid:
                    return None, {"error": f"Task {task_id} not found", "exit_code": 1}

                q = db.query(ScheduledTask).filter(ScheduledTask.name == str(task_id).strip())
                if owner:
                    q = q.filter(ScheduledTask.owner == owner)
                matches = q.order_by(ScheduledTask.created_at.desc()).all()
                if len(matches) == 1:
                    return matches[0], None
                if len(matches) > 1:
                    return None, {
                        "error": f"Task name '{task_id}' matched {len(matches)} tasks; use task_id",
                        "exit_code": 1,
                    }
                return None, {"error": f"Task {task_id} not found", "exit_code": 1}

            name = str(args.get("name") or "").strip()
            if not name:
                return None, {"error": f"task_id is required for {required_for}", "exit_code": 1}

            q = db.query(ScheduledTask).filter(ScheduledTask.name == name)
            if owner:
                q = q.filter(ScheduledTask.owner == owner)
            matches = q.order_by(ScheduledTask.created_at.desc()).all()
            if not matches:
                return None, {"error": f"Task named '{name}' not found", "exit_code": 1}
            if len(matches) > 1:
                return None, {
                    "error": f"Task name '{name}' matched {len(matches)} tasks; use task_id",
                    "exit_code": 1,
                }
            return matches[0], None

        if action == "list":
            q = db.query(ScheduledTask)
            if owner:
                q = q.filter(ScheduledTask.owner == owner)
            status_filter = str(args.get("status") or "").strip().lower()
            if status_filter:
                q = q.filter(ScheduledTask.status == status_filter)
            name_filter = str(args.get("name") or "").strip()
            query_filter = str(
                args.get("query")
                or args.get("search")
                or args.get("pattern")
                or args.get("prompt")
                or args.get("match")
                or ""
            ).strip()
            if name_filter:
                q = q.filter(ScheduledTask.name == name_filter)
            elif query_filter:
                from sqlalchemy import or_
                q = q.filter(or_(
                    ScheduledTask.name.contains(query_filter),
                    ScheduledTask.prompt.contains(query_filter),
                ))
            tasks = q.order_by(ScheduledTask.created_at.desc()).all()
            if not tasks and query_filter and not name_filter:
                # "jokes" or "tells jokes" should still find "Daily joke".
                words = {word.removesuffix("s") for word in re.findall(r"\w{3,}", query_filter.lower())} - {"task"}
                every = db.query(ScheduledTask)
                if owner:
                    every = every.filter(ScheduledTask.owner == owner)
                if status_filter:
                    every = every.filter(ScheduledTask.status == status_filter)
                tasks = [
                    task for task in every.order_by(ScheduledTask.created_at.desc()).all()
                    if any(word in f"{task.name} {task.prompt}".lower() for word in words)
                ]
            if not tasks:
                suffix = f" matching '{name_filter or query_filter}'" if (name_filter or query_filter) else ""
                return {"response": f"No scheduled tasks found{suffix}.", "exit_code": 0}

            lines = [f"Found {len(tasks)} tasks:"]
            task_rows = []
            for idx, t in enumerate(tasks, 1):
                bits = [t.status or "unknown"]
                if t.schedule:
                    bits.append(str(t.schedule))
                if t.schedule == "cron" and t.cron_expression:
                    bits.append(t.cron_expression)
                if t.scheduled_time:
                    bits.append(str(t.scheduled_time))
                if t.schedule != "once" and (zone := _resolve_task_timezone(db, t)):
                    bits.append(f"in {zone} time")
                if t.next_run:
                    bits.append(f"next {t.next_run.isoformat()}Z")
                detail = ", ".join(bits)
                task_rows.append({
                    "name": t.name, "id": t.id, "status": bits[0], "details": detail,
                })
                if t.prompt:
                    detail = f"{detail}; prompt: {t.prompt}"
                lines.append(f"{idx}. {t.name} ({t.id}) — {detail}")
            return {"response": "\n".join(lines), "task_rows": task_rows, "exit_code": 0}

        elif action == "create" and args.get("output_target") == "reminder" and args.get("scheduled_date"):
            from src.tools.calendar import do_manage_calendar
            day, _, clock = str(args["scheduled_date"]).partition("T")
            # "Remind me in 3 minutes to feed the cat" is about feeding the cat.
            about = re.sub(r"^\s*(?:please\s+)?remind\s+(?:me|us)\b.*?\bto\s+(?=\S)", "",
                           str(args.get("name") or args.get("prompt") or "Reminder"), flags=re.I | re.S).rstrip(" .")
            return await do_manage_calendar(json.dumps({
                "action": "create_event", "summary": about[:1].upper() + about[1:],
                "local_start": {"date": day, "time": clock[:5]}, "reminder_minutes": 0,
            }), owner=owner)

        elif action == "create":
            args = _task_structured_schedule(args)
            task_type = args.get("task_type", "llm")
            trigger_type = args.get("trigger_type", "schedule")

            if task_type in ("llm", "research") and not args.get("prompt"):
                return {"error": "Prompt is required for llm/research tasks", "exit_code": 1}
            if task_type == "action" and not args.get("action_name"):
                return {"error": "action_name is required for action tasks", "exit_code": 1}
            denied = _admin_task_action_denied(owner, task_type, args.get("action_name"), args.get("output_target"))
            if denied:
                return denied

            # Compute next_run for schedule triggers
            next_run = None
            scheduled_date = None
            zone = _task_zone(args.get("timezone"))
            if trigger_type == "schedule":
                schedule = args.get("schedule", "daily")
                if args.get('scheduled_date') and schedule != 'once':
                    raise ValueError('scheduled_date is only for schedule=once; use day_of_month and scheduled_time for monthly tasks, or weekdays and scheduled_time for weekly tasks')
                if schedule == "once":
                    scheduled_date = _task_date_utc(args.get("scheduled_date"), zone)
                next_run = compute_next_run(
                    schedule, args.get("scheduled_time", "09:00"),
                    args.get("scheduled_day"), scheduled_date,
                    cron_expression=args.get("cron_expression"),
                    tz_name=zone.key if zone else None,
                )
                if schedule == "once" and next_run is None:
                    return {"error": "scheduled_date must be in the future", "exit_code": 1}
                if schedule == "cron" and next_run is None:
                    return {"error": "A valid cron_expression is required for schedule=cron", "exit_code": 1}

            task_id = str(_uuid.uuid4())
            # Guard each fallback with `or`: args.get("prompt", default) returns
            # None when the key is present but null, and None[:50] raises.
            name = args.get("name") or (args.get("prompt") or args.get("action_name") or "Task")[:50]
            from src.agent_runtime.authority import seal_task_authority

            task = ScheduledTask(
                id=task_id,
                owner=owner,
                name=name,
                prompt=args.get("prompt"),
                request_authority_json=seal_task_authority(
                    args.get("prompt"), task_type, args.get("action_name"), owner=owner),
                task_type=task_type,
                action=args.get("action_name"),
                schedule=args.get("schedule", "daily") if trigger_type == "schedule" else None,
                scheduled_time=args.get("scheduled_time", "09:00") if trigger_type == "schedule" else None,
                timezone=zone.key if zone and trigger_type == "schedule" and args.get("schedule") != "once" else None,
                scheduled_day=args.get("scheduled_day"),
                scheduled_date=scheduled_date,
                cron_expression=args.get("cron_expression") if trigger_type == "schedule" else None,
                trigger_type=trigger_type,
                trigger_event=args.get("trigger_event"),
                trigger_count=args.get("trigger_count"),
                trigger_counter=0,
                next_run=next_run,
                status="active",
                output_target=args.get("output_target", "session"),
            )
            db.add(task)
            db.commit()
            return {"response": f"Created task '{name}' (id: {task_id}){_next_run_text(next_run, zone)}", "task_id": task_id, "exit_code": 0}

        elif action == "edit":
            task, error = _task_by_id_or_exact_name("edit")
            if error:
                return error
            # Strict ownership: the old `task.owner and task.owner != owner`
            # skipped the check on an owner-less task (created in no-login mode
            # or before the legacy-owner sweep), letting any authenticated user
            # reach it. `list` already scopes to an exact owner match.
            if owner and task.owner != owner:
                return {"error": "Access denied", "exit_code": 1}

            # Check the policy against the task as it would be after the
            # edit, so an llm task can't be flipped into a shell action.
            next_task_type = args["task_type"] if args.get("task_type") is not None else task.task_type
            next_action = args["action_name"] if args.get("action_name") is not None else task.action
            next_target = args["output_target"] if args.get("output_target") is not None else task.output_target
            denied = _admin_task_action_denied(owner, next_task_type, next_action, next_target)
            if denied:
                return denied

            asked_zone = _task_zone(args.get("timezone"))
            retimed = any(args.get(field) is not None for field in (
                "schedule", "scheduled_time", "weekdays", "day_of_month", "scheduled_day", "cron_expression"))
            if (asked_zone and retimed and (args.get("schedule") or task.schedule) != "once"
                    and not _resolve_task_timezone(db, task)):
                named_days = any(args.get(field) is not None for field in (
                    "weekdays", "day_of_month", "scheduled_day", "cron_expression"))
                if not named_days and args.get("schedule") in (None, task.schedule) and _crosses_midnight(task, asked_zone):
                    raise ValueError("This task's days are stored in UTC. Supply its weekdays or day_of_month "
                                     "together with the new scheduled_time")
                task.timezone = asked_zone.key
            if 'weekdays' in args or 'day_of_month' in args:
                clock = task.scheduled_time
                if task.schedule == 'cron':
                    fields = (task.cron_expression or '').split()
                    clock = (f'{fields[1]}:{fields[0]}' if len(fields) == 5
                             and fields[0].isdigit() and fields[1].isdigit() else None)
                args = _task_structured_schedule({
                    'trigger_type': task.trigger_type or 'schedule', **args,
                }, fallback_time=clock)
            if ((args.get('schedule') or task.schedule) == 'cron'
                    and args.get('scheduled_time') is not None
                    and args.get('cron_expression') is None):
                from datetime import datetime
                try:
                    clock = datetime.strptime(args['scheduled_time'], '%H:%M')
                except (TypeError, ValueError) as exc:
                    raise ValueError('scheduled_time must be HH:MM') from exc
                fields = (task.cron_expression or '').split()
                if len(fields) != 5:
                    raise ValueError('Supply cron_expression to retime a schedule without a five-field cron expression')
                # For cron tasks the executable clock lives in the expression,
                # not the legacy scheduled_time column used by simple schedules.
                args = {**args, 'scheduled_time': clock.strftime('%H:%M'),
                        'cron_expression': ' '.join([str(clock.minute), str(clock.hour), *fields[2:]])}
            changed = []
            for field in ("name", "prompt", "output_target"):
                if args.get(field) is not None:
                    setattr(task, field, args[field])
                    changed.append(field)
            if args.get("task_type") is not None:
                task.task_type = args["task_type"]
                changed.append("task_type")
            if args.get("action_name") is not None:
                task.action = args["action_name"]
                changed.append("action")
            if any(args.get(field) is not None for field in ("prompt", "task_type", "action_name")):
                from src.agent_runtime.authority import seal_task_authority
                task.request_authority_json = seal_task_authority(
                    task.prompt, task.task_type, task.action, owner=owner)
            if args.get("trigger_type") is not None:
                task.trigger_type = args["trigger_type"]
                changed.append("trigger_type")
            if args.get("trigger_event") is not None:
                task.trigger_event = args["trigger_event"]
                changed.append("trigger_event")
            if args.get("trigger_count") is not None:
                task.trigger_count = args["trigger_count"]
                changed.append("trigger_count")

            schedule_changed = False
            zone = None
            for field in ("schedule", "scheduled_time", "scheduled_day", "cron_expression"):
                if args.get(field) is not None:
                    setattr(task, field, args[field])
                    changed.append(field)
                    schedule_changed = True
            if "scheduled_date" in args:
                if args.get('scheduled_date') and task.schedule != 'once':
                    raise ValueError('scheduled_date is only for schedule=once; use day_of_month and scheduled_time for monthly tasks, or weekdays and scheduled_time for weekly tasks')
                task.scheduled_date = _task_date_utc(args["scheduled_date"], asked_zone)
                changed.append("scheduled_date")
                schedule_changed = True

            if schedule_changed and (task.trigger_type or "schedule") == "schedule":
                if task.schedule == "once" and task.scheduled_date is None:
                    raise ValueError(_NO_TASK_DATE)
                zone = _resolve_task_timezone(db, task)
                task.next_run = compute_next_run(
                    task.schedule, task.scheduled_time, task.scheduled_day,
                    task.scheduled_date,
                    cron_expression=task.cron_expression,
                    tz_name=zone,
                )
                if task.schedule == "once" and task.next_run is None:
                    raise ValueError("scheduled_date must be in the future")
                if task.schedule == "cron" and task.next_run is None:
                    raise ValueError("A valid cron_expression is required for schedule=cron")

            db.commit()
            answer = f"Updated task '{task.name}': {', '.join(changed)}"
            if asked_zone and schedule_changed:
                answer += _next_run_text(task.next_run, asked_zone)
            elif zone and task.schedule != "once" and task.next_run:
                # The model may have converted to UTC, as it does for other tasks.
                answer += f". Its schedule is in {zone} time, not UTC. Next run: {task.next_run.isoformat()}Z"
            elif not schedule_changed and task.schedule and task.next_run:
                shown = _task_zone(_resolve_task_timezone(db, task))
                answer += f". The schedule was not changed{_next_run_text(task.next_run, shown)}"
            return {"response": answer, "exit_code": 0}

        elif action == "delete":
            task, error = _task_by_id_or_exact_name("delete")
            if error:
                return error
            if owner and task.owner != owner:
                return {"error": "Access denied", "exit_code": 1}
            name = task.name
            db.delete(task)
            db.commit()
            return {"response": f"Deleted task '{name}'", "exit_code": 0}

        elif action in ("pause", "resume"):
            task, error = _task_by_id_or_exact_name(action)
            if error:
                return error
            if owner and task.owner != owner:
                return {"error": "Access denied", "exit_code": 1}

            if action == "pause":
                task.status = "paused"
            else:
                denied = _admin_task_action_denied(owner, task.task_type, task.action, task.output_target)
                if denied:
                    return denied
                task.status = "active"
                if (task.trigger_type or "schedule") == "schedule":
                    task.next_run = compute_next_run(
                        task.schedule, task.scheduled_time, task.scheduled_day,
                        task.scheduled_date,
                        cron_expression=task.cron_expression,
                        tz_name=_resolve_task_timezone(db, task),
                    )
                    if task.schedule == "once" and task.next_run is None:
                        raise ValueError("A future scheduled_date is required to resume this one-off task")
                    if task.schedule == "cron" and task.next_run is None:
                        raise ValueError("A valid cron_expression is required to resume this task")
            db.commit()
            return {"response": f"Task '{task.name}' {action}d", "exit_code": 0}

        elif action == "run":
            task, error = _task_by_id_or_exact_name("run")
            if error:
                return error
            if owner and task.owner != owner:
                return {"error": "Access denied", "exit_code": 1}
            denied = _admin_task_action_denied(owner, task.task_type, task.action, task.output_target)
            if denied:
                return denied

            from src.event_bus import get_task_scheduler
            scheduler = get_task_scheduler()
            if scheduler:
                started = await scheduler.run_task_now(task.id)
                if started:
                    return {"response": f"Task '{task.name}' triggered", "exit_code": 0}
                else:
                    return {"error": "Task is already running", "exit_code": 1}
            return {"error": "Task scheduler not available", "exit_code": 1}

        else:
            return {"error": f"Unknown action: {action}", "exit_code": 1}

    except Exception as e:
        logger.error(f"manage_tasks error: {e}")
        return {"error": str(e), "exit_code": 1}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# API call tool
# ---------------------------------------------------------------------------

async def do_api_call(content: str) -> Dict:
    """Execute an API call to a registered integration."""
    from src.integrations import execute_api_call, load_integrations
    try:
        args = json.loads(content)
    except json.JSONDecodeError:
        # Try line-based format: integration\nmethod path\nbody
        lines = content.strip().split("\n")
        args = {"integration": lines[0].strip() if lines else ""}
        if len(lines) > 1:
            parts = lines[1].strip().split(" ", 1)
            args["method"] = parts[0] if parts else "GET"
            args["path"] = parts[1] if len(parts) > 1 else "/"
        if len(lines) > 2:
            try:
                args["body"] = json.loads("\n".join(lines[2:]))
            except json.JSONDecodeError:
                pass

    integration_name = args.get("integration", "")
    from src.agent_runtime.remote_resources import active_backend_operation
    bound = active_backend_operation()
    if bound is not None:
        bound.validate()
        if bound.resource.namespace != "integration":
            return {"error": "API call has no integration resource binding", "exit_code": 1}
        integration_name = bound.resource.server_id
    integrations = load_integrations()
    intg = next((i for i in integrations if i["id"] == integration_name
                 or (bound is None and i["name"].lower() == integration_name.lower())), None)
    if not intg:
        available = ", ".join(i["name"] for i in integrations if i.get("enabled", True))
        return {"error": f"No integration matching '{integration_name}'. Available: {available or 'none configured'}", "exit_code": 1}

    return await execute_api_call(
        intg["id"],
        args.get("method", "GET"),
        args.get("path", "/"),
        params=args.get("params"),
        body=args.get("body"),
        extra_headers=args.get("headers"),
    )


# Paths the generic `app_api` tool will refuse to call. Auth/token/user
# administration and host shell execution are too risky to route through an
# agent surface even when the agent is admin-context; accidental account or
# command mistakes have permanent blast radius.
_APP_API_BLOCKLIST_PREFIXES = (
    "/api/auth",           # login/logout/password
    "/api/users",          # user CRUD (bare /api/users list+create+delete must also block)
    "/api/tokens",         # api token mgmt (bare /api/tokens list+create must also block)
    "/api/admin",          # admin one-shots (wipe etc.)
    "/api/shell",          # host shell execution must stay behind named command tooling
    "/api/vault",          # Bitwarden/vault credential and session management
    "/api/export",         # full settings/credential backup export
    "/api/import",         # bulk backup restore/import
    "/api/backup/restore", # legacy destructive restore path
)

# (method, prefix) pairs to refuse specifically. Used for endpoints
# where GET is fine but writes are destructive or host-control shaped.
# Saw the agent wipe cookbook_state.json (presets + tasks) by POSTing
# {"tasks": []} to /api/cookbook/state, which overwrote the whole file.
# Use dedicated tools or UI flows instead.
_APP_API_BLOCKLIST_METHOD_PATH = (
    ("POST",   "/api/tools"),  # global tool policy is changed by a human in Settings
    # MCP server registration, reconnect, toggles, tool policy, deletion, and OAuth
    # exchange are host-control / credential-authority mutations (GET read-only stays allowed).
    ("POST",   "/api/mcp/servers"),
    ("PUT",    "/api/mcp/servers"),
    ("PATCH",  "/api/mcp/servers"),
    ("DELETE", "/api/mcp/servers"),
    ("POST",   "/api/mcp/oauth"),
    ("GET",    "/api/mcp/oauth"),  # the callback GET runs the same code exchange
    # The mail tools check whether the user asked for the change.
    ("POST",   "/api/email"),
    ("PUT",    "/api/email"),
    ("PATCH",  "/api/email"),
    ("DELETE", "/api/email"),
    ("POST",   "/api/codex/emails"),
    ("GET",    "/api/email/accounts"),  # owner-filtered in tool context; use list_email_accounts MCP tool
    ("POST",   "/api/cookbook/state"),   # whole-file overwrite — agent must use serve_preset/serve_model instead
    ("DELETE", "/api/cookbook/state"),
    # Host-control routes: package install, engine rebuild, and process
    # signalling should not be reachable through the generic API bridge.
    ("POST",   "/api/cookbook/packages/install"),
    ("POST",   "/api/cookbook/rebuild-engine"),
    ("POST",   "/api/cookbook/kill-pid"),
    # Use the named tools (download_model / serve_model) — they handle
    # host-name resolution, per-host env_prefix, AND register the task
    # in cookbook state so it shows in the UI + list_downloads. Hitting
    # the raw endpoint via app_api skips all of that → orphan task.
    ("POST",   "/api/model/download"),
    ("POST",   "/api/model/serve"),
    # Use trigger_research — it returns a UI hint so the Deep Research
    # sidebar surfaces the session. Raw start works but the agent
    # fumbles the payload + the session doesn't reliably show up.
    ("POST",   "/api/research/start"),
    # Use web_search — the HTTP search route is UI-shaped and generic
    # app_api calls can return empty/poorly formatted results compared with the
    # named tool's source-aware output.
    ("GET",    "/api/search"),
    ("POST",   "/api/search"),
    # Use the named tools — they handle owner attribution, natural-
    # language due_date parsing, timezone, dedup, and tag/category
    # normalization. Hitting the raw endpoint via app_api saves a
    # note/event with the wrong fields, no reminder, or the wrong tz.
    ("POST",   "/api/notes"),
    ("PUT",    "/api/notes"),
    ("DELETE", "/api/notes"),
    ("POST",   "/api/calendar/events"),
    ("PUT",    "/api/calendar/events"),
    ("DELETE", "/api/calendar/events"),
)


def _matches_app_api_prefix(candidate: str, prefix: str) -> bool:
    """Segment-boundary case-insensitive prefix check for app_api blocklists."""
    c = (candidate or "").rstrip("/").lower() or "/"
    p = prefix.rstrip("/").lower()
    return c == p or c.startswith(p + "/")


def normalize_app_api_path(raw_path: str) -> tuple[str, str]:
    """Return the path that app_api checks and sends, or "" and why it is refused.

    Every check on an app_api path must use this form.
    """
    import posixpath
    from urllib.parse import unquote

    raw_path = raw_path.strip()
    # Reject query/fragment smuggling, backslashes, and control characters in path.
    if any(ch in raw_path for ch in ("?", "#", "\\")) or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path):
        return "", f"Invalid app_api path: {raw_path}"
    # Iteratively percent-decode to detect single/double-encoded traversal or slashes.
    decoded = raw_path
    for _ in range(3):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if any(ch in decoded for ch in ("?", "#", "\\")) or any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded):
        return "", f"Invalid encoded app_api path: {raw_path}"
    # The decoded form is what the checks below see and what is sent, and the
    # server decodes it once more. A path that is still encoded after the loop
    # would be checked as one route and served as another.
    if unquote(decoded) != decoded:
        return "", f"Invalid encoded app_api path: {raw_path}"
    if not decoded.startswith("/"):
        decoded = "/" + decoded
    # Reject explicit dot-segments (.. or .) before collapsing slashes.
    raw_segments = [seg for seg in decoded.split("/") if seg]
    if any(seg in (".", "..") for seg in raw_segments):
        return "", f"Path traversal is not allowed via app_api: {raw_path}"
    # Collapse repeated slashes (including POSIX-preserved leading '//') before normpath.
    collapsed = "/" + "/".join(raw_segments)
    path = posixpath.normpath(collapsed)
    if not path.startswith("/"):
        path = "/" + path
    return path, ""


async def do_app_api(content: str, owner: Optional[str] = None) -> Dict:
    """Generic loopback to allowed internal Odysseus API endpoints. Lets the
    agent reach the full UI-button surface (cookbook, email, notes,
    calendar, skills, sessions, gallery, research, etc.) without us
    landing a named tool wrapper for every one.

    Args (JSON):
      action: "call" (default) | "endpoints"
      path:   "/api/cookbook/gpus"     # required for call
      method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE" (default GET)
      body:   <object>                 # JSON body for POST/PUT/PATCH
      query:  <object>                 # querystring params

    The `endpoints` action returns the OpenAPI surface (method + path +
    summary) so the agent can discover what's reachable. A blocklist
    refuses sensitive auth/user/admin/shell paths and method-specific
    host-control routes to keep blast radius bounded.
    """
    # `_internal_headers` and `_INTERNAL_BASE` still live in
    # tool_implementations.py (shared by many domain tools). Function-local
    # import avoids a top-level circular dependency until a later task
    # relocates them.
    from src.tool_implementations import _internal_headers, _INTERNAL_BASE

    import httpx
    try:
        args = _parse_tool_args(content) if content.strip() else {}
    except ValueError:
        return {"error": "Invalid JSON arguments", "exit_code": 1}

    action = (args.get("action") or "call").lower()
    base = _INTERNAL_BASE

    if action == "endpoints":
        # Fetch FastAPI's OpenAPI schema so the agent can discover any
        # endpoint without us pre-listing them. Filter by an optional
        # `filter` keyword (substring match on path or summary).
        kw = (args.get("filter") or "").lower()
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(f"{base}/openapi.json",
                                        headers=_internal_headers())
                data = resp.json()
        except Exception as e:
            return {"error": f"OpenAPI fetch failed: {e}", "exit_code": 1}
        rows: List[Dict[str, Any]] = []
        for path, methods in (data.get("paths") or {}).items():
            if not isinstance(methods, dict):
                continue
            path_lower = path.lower()
            if any(_matches_app_api_prefix(path_lower, p) for p in _APP_API_BLOCKLIST_PREFIXES):
                continue
            for method, op in methods.items():
                if method.lower() not in ("get", "post", "put", "patch", "delete"):
                    continue
                if any(
                    method.upper() == m and _matches_app_api_prefix(path_lower, p)
                    for m, p in _APP_API_BLOCKLIST_METHOD_PATH
                ):
                    continue
                summary = (op or {}).get("summary") or (op or {}).get("description") or ""
                if isinstance(summary, str):
                    summary = summary.strip().split("\n")[0][:140]
                if kw and kw not in path.lower() and kw not in (summary or "").lower():
                    continue
                rows.append({"method": method.upper(), "path": path, "summary": summary})
        rows.sort(key=lambda r: (r["path"], r["method"]))
        if not rows:
            return {"output": f"No endpoints match filter {kw!r}." if kw else "No endpoints found.", "exit_code": 0}
        lines = [f"{len(rows)} endpoint(s)" + (f" matching {kw!r}" if kw else "") + ":"]
        for r in rows[:200]:
            line = f"  {r['method']:6s} {r['path']}"
            if r["summary"]:
                line += f"  — {r['summary']}"
            lines.append(line)
        if len(rows) > 200:
            lines.append(f"  ...({len(rows) - 200} more — filter to narrow)")
        return {"output": "\n".join(lines), "endpoints": rows, "exit_code": 0}

    # action == "call"
    raw_path = args.get("path") or ""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"error": "path is required (e.g. '/api/cookbook/gpus')", "exit_code": 1}
    path, path_error = normalize_app_api_path(raw_path)
    if path_error:
        return {"error": path_error, "exit_code": 1}
    path_lower = path.lower()

    if any(_matches_app_api_prefix(path_lower, p) for p in _APP_API_BLOCKLIST_PREFIXES):
        return {"error": f"Path blocked for safety: {path}. Sensitive endpoints are off-limits via app_api.", "exit_code": 1}

    method = (args.get("method") or "GET").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return {"error": f"Unsupported method: {method}", "exit_code": 1}
    if any(method == m and _matches_app_api_prefix(path_lower, p) for m, p in _APP_API_BLOCKLIST_METHOD_PATH):
        if _matches_app_api_prefix(path_lower, "/api/tools"):
            return {"error": "Tool policy cannot be replaced from chat. Re-enable tools in Settings > Agent Tools; use manage_settings to list or disable them.", "exit_code": 1}
        if _matches_app_api_prefix(path_lower, "/api/mcp/servers") or _matches_app_api_prefix(path_lower, "/api/mcp/oauth"):
            return {"error": "MCP server and tool policy cannot be changed from chat. Ask the user to change it in Settings > Integrations.", "exit_code": 1}
        if method != "GET" and any(_matches_app_api_prefix(path_lower, p) for p in ("/api/email", "/api/codex/emails")):
            return {"error": f"Don't {method} {path} via app_api - use the email tools, such as `send_email`, `archive_email`, `delete_email` or `bulk_email`.", "exit_code": 1}
        if "/api/email/accounts" in path_lower:
            return {"error": "Don't use /api/email/accounts via app_api - it is owner-filtered in tool context and may return empty. Use the `list_email_accounts` email tool, then pass `account` to list_emails/read_email.", "exit_code": 1}
        if "/api/cookbook/packages/install" in path_lower:
            return {"error": "Don't POST /api/cookbook/packages/install via app_api - package installation is host code execution. Use the dedicated Cookbook dependency UI/flow instead.", "exit_code": 1}
        if "/api/cookbook/rebuild-engine" in path_lower:
            return {"error": "Don't POST /api/cookbook/rebuild-engine via app_api - engine rebuild mutates local or remote host state. Use the dedicated Cookbook UI/flow instead.", "exit_code": 1}
        if "/api/cookbook/kill-pid" in path_lower:
            return {"error": "Don't POST /api/cookbook/kill-pid via app_api - process signalling is host control. Use the dedicated Cookbook stop/diagnostic flow instead.", "exit_code": 1}
        if "/api/model/download" in path_lower:
            return {"error": "Don't POST /api/model/download directly - use the `download_model` tool (it resolves the server name, sets the venv env_prefix, and registers the task so it shows in the UI).", "exit_code": 1}
        if "/api/model/serve" in path_lower:
            return {"error": "Don't POST /api/model/serve directly - use the `serve_model` or `serve_preset` tool (handles host resolution, env_prefix, and cookbook tracking).", "exit_code": 1}
        if "/api/research/start" in path_lower:
            return {"error": "Don't POST /api/research/start directly - use the `trigger_research` tool (it surfaces the session in the Deep Research sidebar).", "exit_code": 1}
        if "/api/search" in path_lower:
            return {"error": "Don't hit /api/search via app_api - use the `web_search` tool for online lookups, or `web_fetch` for a specific URL.", "exit_code": 1}
        if "/api/notes" in path_lower:
            return {"error": "Don't hit /api/notes via app_api - use the `manage_notes` tool. It accepts natural-language due_date ('11pm today', 'tomorrow at 9am'), fires reminders from the due_date itself (no separate calendar event), and uses the caller's timezone. The raw endpoint requires ISO-UTC + a separate calendar event, both of which the agent tends to get wrong.", "exit_code": 1}
        if "/api/calendar/events" in path_lower:
            return {"error": "Don't hit /api/calendar/events via app_api - use the `manage_calendar` tool. It handles tz-aware natural-language datetimes and reminder_minutes correctly. If the user wants a note + reminder, prefer `manage_notes` with due_date - it bundles both.", "exit_code": 1}
        return {"error": f"{method} {path} is blocked - it overwrites the whole cookbook state file. Use list_serve_presets / serve_preset / serve_model instead.", "exit_code": 1}

    body = args.get("body")
    query = args.get("query") or None
    # Pass owner so the backend impersonates the user — without this,
    # POSTs (notes, calendar, todos, ...) get owner="internal-tool"
    # and the user that asked for them can't see the result.
    headers = {**_internal_headers(owner=owner), "Content-Type": "application/json"}

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.request(
                method, f"{base}{path}",
                json=body if body is not None and method in ("POST", "PUT", "PATCH") else None,
                params=query,
                headers=headers,
            )
        # Try to parse JSON; fall back to raw text.
        try:
            payload = resp.json()
            preview = json.dumps(payload, indent=2, default=str)
            if len(preview) > 4000:
                preview = preview[:4000] + "\n... (truncated)"
        except Exception:
            payload = None
            preview = (resp.text or "")[:4000]
        if resp.status_code >= 400:
            return {
                "error": f"{method} {path} -> HTTP {resp.status_code}",
                "status_code": resp.status_code,
                "body": preview,
                "exit_code": 1,
                "untrusted_content": True,
            }
        return {
            "output": f"{method} {path} -> {resp.status_code}\n{preview}",
            "status_code": resp.status_code,
            "json": payload,
            "exit_code": 0,
        }
    except Exception as e:
        return {"error": f"{method} {path} failed: {e}", "exit_code": 1}
