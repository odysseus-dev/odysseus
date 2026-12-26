"""App-level foreground stops (heartbeat / UI requests) must defer a running
scheduled task, not record it as a user stop that skips to the next slot."""
import asyncio

from src.task_scheduler import TaskScheduler


class _Handle:
    cancelled = False

    def done(self):
        return False

    def cancel(self):
        self.cancelled = True

    def cancelling(self):
        return 0


def test_foreground_stop_tags_task_for_deferral(monkeypatch):
    sched = TaskScheduler(session_manager=None)
    handle = _Handle()
    sched._executing = {"t1"}
    sched._task_handles = {"t1": handle}
    messages = []
    monkeypatch.setattr(sched, "_mark_run_aborted", lambda task_id, message="": messages.append(message) or True)

    stopped = asyncio.run(sched.stop_background_tasks_for_foreground(reason="heartbeat"))

    assert stopped == 2 and handle.cancelled
    assert sched._foreground_stopped() == {"t1"}
    assert messages == ["Paused because Odysseus became active"]


def test_explicit_stop_reaches_the_task_handler_without_a_foreground_pause(monkeypatch):
    from src.interactive_gate import should_track_interactive_request

    monkeypatch.setenv("BACKGROUND_TASK_FOREGROUND_GATE", "true")
    assert not should_track_interactive_request("/api/tasks/t1/stop", "POST")
    assert should_track_interactive_request("/api/tasks/t1/run", "POST")
    assert should_track_interactive_request("/api/chat", "POST")


def test_foreground_activity_preserves_a_stop_in_progress(monkeypatch):
    sched = TaskScheduler(session_manager=None)
    handle = _Handle()
    monkeypatch.setattr(handle, "cancelling", lambda: 1)
    sched._executing = {"t1"}
    sched._task_handles = {"t1": handle}
    messages = []
    monkeypatch.setattr(sched, "_mark_run_aborted", lambda task_id, message: messages.append(message))

    assert asyncio.run(sched.stop_background_tasks_for_foreground()) == 0
    assert not handle.cancelled
    assert not sched._foreground_stopped()
    assert messages == []
