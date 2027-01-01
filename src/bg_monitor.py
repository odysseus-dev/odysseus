"""Singleton monitor for exactly linked background-job continuations.

The monitor processes jobs serially. Only provider failures with no observed
execution evidence can retry, with persisted attempt bounds and backoff. The
pre-execution barrier prevents replay after cancellation or lost diagnostics.
Approval cards are delivered once for the next foreground turn.
"""

from __future__ import annotations

import asyncio
import time
import logging
from contextlib import aclosing
from dataclasses import replace
from enum import Enum, auto

from core.atomic_io import store_transaction
from src.agent_runtime.outcome import OutcomeReader, RunOutcome
from src import bg_jobs
from src.owner_identity import is_local_operator
from src.prompt_security import untrusted_context_message
from src.tool_history import context_record

logger = logging.getLogger(__name__)

_monitor_task = None
POLL_INTERVAL_S = 5
# The follow-up agent run is allowed a few rounds to actually continue the task
# (e.g. after `pip install` finishes, run the transcription).
_FOLLOWUP_MAX_ROUNDS = 12
_JOB_OUTPUT_SOURCE = "background job output"


class FollowupResult(Enum):
    RETRYABLE_LATER = auto()
    COMPLETED = auto()
    TERMINAL_UNFOLLOWABLE = auto()


def _background_result_message(rec):
    inject = (
        f"[Background job {rec['id']} finished]\n\n"
        f"{bg_jobs.result_text(rec)}\n\n"
        "Continue the task using this output. Don't repeat work that's already done. "
        "If the task is now complete, give the user the final result."
    )
    return untrusted_context_message(_JOB_OUTPUT_SOURCE, inject)


def _settle_launch_effect(resource, rec):
    """Record the exact job's settlement against its durable launch claim.

    Uses only the Wave 3-validated job identity and typed lifecycle facts from
    the server-owned record. Settlement is execution evidence; the delivered
    output remains attributed content and verifies nothing. Failure to load or
    settle recorded evidence requires manual review instead of a follow-up.
    """
    try:
        from src.agent_runtime.effect_adapters import settle_background_job
        from src.agent_tools.bg_job_tools import job_lifecycle_facts
        return settle_background_job(resource, job_lifecycle_facts(rec))
    except Exception as error:  # noqa: BLE001
        logger.warning("bg-followup: effect settlement for %s was not recorded: %s", rec.get("id"), error)
        return None


async def _drain_agent(sess, messages, request_authority=None):
    """Return a RunOutcome, also unpackable as (final_prose, tool_events).

    Tool events retain the live chat's standard card shape.
    """
    from src.agent_runtime.authority import RequestAuthority
    from src.agent_runtime.canonical_adapter import stream_application_turn
    reader = OutcomeReader()
    request_authority = replace(
        request_authority or RequestAuthority.admitted_empty(
            owner=getattr(sess, "owner", None), session_id=sess.id),
        inherited=True,
    )
    # Without sign-in the turn runs as in the chat itself, with nobody named,
    # also when the startup sweep has stored the chat under an account.
    owner = None if is_local_operator(request_authority.owner) else getattr(sess, "owner", None)
    async with aclosing(stream_application_turn(
        endpoint_url=sess.endpoint_url,
        model=sess.model,
        messages=messages,
        headers=getattr(sess, "headers", None),
        context_length=getattr(sess, "context_length", 0) or 0,
        session_id=sess.id,
        max_tokens=4096,
        max_rounds=_FOLLOWUP_MAX_ROUNDS,
        max_tool_calls=0,
        owner=owner,
        workspace=request_authority.workspace or None,
        request_authority=request_authority,
    )) as stream:
        try:
            async for chunk in stream:
                reader.feed(chunk)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("bg-followup stream interrupted", exc_info=True)
            return reader.finish(interrupted=True)
    return reader.finish()


_FOLLOWUP_MAX_ATTEMPTS = 3


@store_transaction(lambda: bg_jobs._STORE)
def _followup_attempt(rec, *, outcome=None):
    """Persist the retry barrier before execution against the exact job snapshot.

    A crash, cancellation or lost diagnostics leaves retry_safe false. A future
    tick retires that continuation instead of replaying uncertain effects.
    """
    jobs = bg_jobs._load()
    current = jobs.get(rec['id'])
    if current != rec:
        return False
    if outcome is None:
        current['followup_attempts'] = current.get('followup_attempts', 0) + 1
        current['followup_retry_safe'] = False
    else:
        current['followup_retry_safe'] = outcome.retry_safe
        current['followup_outcome'] = outcome.status
        current['followup_error'] = outcome.completion_error
        current['followup_retry_after'] = time.time() + POLL_INTERVAL_S * 2 ** current['followup_attempts']
    bg_jobs._save(jobs)
    rec.update(current)
    return True


async def _run_followup(rec: dict) -> FollowupResult:
    """Continue only an exactly linked result; distinguish retry from terminal."""
    from src.ai_interaction import get_session_manager
    from core.models import ChatMessage

    sm = get_session_manager()
    if not sm:
        return FollowupResult.RETRYABLE_LATER
    sess = sm.get_session(rec["session_id"])
    if not sess:
        # Session was deleted — nothing to continue. Consider it handled so we
        # don't retry forever.
        logger.info("bg-followup: session %s gone for job %s — skipping", rec.get("session_id"), rec.get("id"))
        # The job is retired without a continuation, then pruned with its
        # publication. Settle its launch effect first so it is not left RUNNING.
        from src.agent_runtime.process_resources import job_from_record, validate_job
        try:
            resource = job_from_record(rec)
            validate_job(resource)
        except (ValueError, TypeError, OSError, RuntimeError):
            pass  # no validated linkage: nothing may be settled
        else:
            _settle_launch_effect(resource, rec)
        return FollowupResult.TERMINAL_UNFOLLOWABLE

    # Don't write into a session that's mid-stream. The followup appends to
    # history + save_sessions(); a concurrent live turn does the same, and with
    # no per-session lock the two interleave (reordered/clobbered messages).
    # Defer — return False so we retry on the next tick once the turn finishes.
    try:
        from src import agent_runs
        if agent_runs.is_active(sess.id):
            logger.info("bg-followup: session %s busy (live turn) — deferring job %s", sess.id, rec.get("id"))
            return FollowupResult.RETRYABLE_LATER
    except Exception:
        pass

    from src.agent_runtime.authority import restore_background_authority
    from src.settings import get_setting
    authority = restore_background_authority(
        rec["id"], owner=getattr(sess, "owner", None), session_id=sess.id)
    # A result can trigger a continuation only through the immutable producer
    # linkage, never merely because it names an existing chat.
    from src.agent_runtime.process_resources import job_from_record, validate_job
    try:
        resource = job_from_record(rec)
        validate_job(resource)
        launch_assessments = _settle_launch_effect(resource, rec)
        if launch_assessments is None:
            return FollowupResult.TERMINAL_UNFOLLOWABLE
        launch_outcome = RunOutcome(effect_assessments=[item.to_dict() for item in launch_assessments])
        if launch_outcome.effects_block_completion:
            # Even starting a model continuation could retry this uncertain
            # operation. Its owner must reconcile it before another run.
            return FollowupResult.TERMINAL_UNFOLLOWABLE
        # The restore above admitted the owner of this chat, or left no grants.
        if not authority.grants or (resource.owner, resource.thread_id, resource.request_id) != (
                authority.owner, sess.id, authority.request_id):
            return FollowupResult.TERMINAL_UNFOLLOWABLE
    except (ValueError, TypeError, OSError, RuntimeError):
        return FollowupResult.TERMINAL_UNFOLLOWABLE
    context = sess.get_context_messages()
    context.append(_background_result_message(rec))
    authority = authority.restrict(disabled_tools=get_setting("disabled_tools", []) or ())
    # Read the current record so retries survive restarts and stale poll snapshots.
    current = bg_jobs.peek(rec['id'])
    if current is None or current.get('resource_identity') != rec.get('resource_identity'):
        return FollowupResult.RETRYABLE_LATER
    rec.update(current)
    if (rec.get('followup_attempts', 0) >= _FOLLOWUP_MAX_ATTEMPTS
            or rec.get('followup_retry_safe') is False):
        logger.warning("bg-followup: job %s needs manual continuation after an uncertain or exhausted attempt", rec['id'])
        return FollowupResult.TERMINAL_UNFOLLOWABLE
    if rec.get('followup_retry_after', 0) > time.time():
        return FollowupResult.RETRYABLE_LATER
    if not _followup_attempt(rec):
        return FollowupResult.RETRYABLE_LATER
    result = await _drain_agent(sess, context, request_authority=authority)
    if not isinstance(result, RunOutcome):
        raise TypeError("Background continuation did not provide a RunOutcome")
    # The launch belongs to an earlier run, while the continuation has its own
    # journal. Both sets of authoritative assessments govern this completion.
    result.effect_assessments.extend(launch_outcome.effect_assessments)
    if result.effects_block_completion:
        result.retry_safe = False
    if not _followup_attempt(rec, outcome=result):
        return FollowupResult.RETRYABLE_LATER
    if not result.safe_to_complete and result.status != 'awaiting_user':
        if result.retry_safe and rec['followup_attempts'] < _FOLLOWUP_MAX_ATTEMPTS:
            return FollowupResult.RETRYABLE_LATER
        return FollowupResult.TERMINAL_UNFOLLOWABLE
    full, tool_events = result
    # An awaited continuation must not deliver a result after its immutable
    # linkage disappears or is replaced. This check grants no new authority.
    try:
        validate_job(resource)
    except (ValueError, TypeError, OSError, RuntimeError):
        return FollowupResult.TERMINAL_UNFOLLOWABLE

    # Persist ONLY the assistant continuation so it renders as a normal agent
    # turn — a standard chat bubble plus `tool_events` that the frontend
    # rebuilds into the usual agent-thread tool cards (chatRenderer:1494). The
    # trigger isn't saved as its own message (it'd be an out-of-place bubble);
    # the raw job output is stashed in metadata for traceability instead.
    sm.add_message(sess.id, ChatMessage(
        "assistant", full,
        metadata={
            "tool_events": tool_events,
            "model": sess.model,
            "bg_job_id": rec["id"],
            "run_outcome": result.status,
            "bg_result": bg_jobs.result_text(rec)[:4000],
            **context_record([_JOB_OUTPUT_SOURCE]),
        },
    ))
    sm.save_sessions()
    logger.info("bg-followup: auto-continued session %s for job %s (%d chars, %d tools)",
                sess.id, rec["id"], len(full), len(tool_events))
    # Approval delivery is allowed once, but cannot retire uncertain effects as
    # a successful follow-up. The persisted barrier prevents automatic replay.
    return (FollowupResult.TERMINAL_UNFOLLOWABLE if result.effects_block_completion
            else FollowupResult.COMPLETED)


async def _process_followup(rec):
    outcome = await _run_followup(rec)
    if outcome is FollowupResult.COMPLETED:
        from src.agent_runtime.process_resources import job_from_record
        bg_jobs.mark_followed_up(rec["id"], expected=job_from_record(rec))
    elif outcome is FollowupResult.TERMINAL_UNFOLLOWABLE:
        if not bg_jobs.mark_unfollowable(rec["id"], expected_record=rec):
            return FollowupResult.RETRYABLE_LATER
        logger.warning("bg-followup: job %s continuation retired from pending (outcome=%s)",
                       rec.get("id"), rec.get("followup_outcome", "invalid linkage or interrupted attempt"))
    return outcome


async def _loop():
    while True:
        try:
            for rec in bg_jobs.pending_followups():
                try:
                    await _process_followup(rec)
                except Exception as e:
                    # A persisted attempt barrier prevents replay after uncertain effects.
                    logger.warning("bg-followup failed for %s; retry barrier retained: %s", rec.get("id"), e)
        except Exception as e:
            logger.warning("bg-monitor tick error: %s", e)
        await asyncio.sleep(POLL_INTERVAL_S)


def start_bg_monitor():
    """Idempotent — start the always-on background-job monitor."""
    global _monitor_task
    if _monitor_task and not _monitor_task.done():
        return _monitor_task
    _monitor_task = asyncio.create_task(_loop())
    logger.info("Background-job monitor started (poll %ds)", POLL_INTERVAL_S)
    return _monitor_task
