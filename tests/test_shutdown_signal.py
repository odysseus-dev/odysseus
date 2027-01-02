"""Graceful-shutdown signalling tests (HARNESS-owned).

SSE / streaming responses never complete on their own, so uvicorn's graceful
shutdown would wait for an open browser stream up to the whole
``timeout_graceful_shutdown`` window. src.shutdown is a process-wide flag that
the SIGTERM/SIGINT handler flips and every streaming generator checks, so a
restart ends open streams promptly while ordinary in-flight requests still
finish.
"""
import asyncio
import signal
from pathlib import Path

from src import shutdown

ROOT = Path(__file__).resolve().parent.parent


def test_request_shutdown_is_sticky_and_resettable():
    shutdown.reset()
    try:
        assert shutdown.is_shutting_down() is False
        shutdown.request_shutdown()
        assert shutdown.is_shutting_down() is True
        # idempotent
        shutdown.request_shutdown()
        assert shutdown.is_shutting_down() is True
    finally:
        shutdown.reset()
    assert shutdown.is_shutting_down() is False


def test_streaming_generators_check_the_shutdown_flag():
    # editor bridge SSE + chat stream/resume + research + email events + shell.
    for rel in (
        "routes/editor_agent_routes.py",
        "routes/chat_routes.py",
        "routes/research/research_routes.py",
        "routes/email/email_routes.py",
        "routes/shell_routes.py",
    ):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "_shutdown.is_shutting_down()" in src, rel


async def test_the_signal_ends_open_answers_however_the_server_was_started(monkeypatch):
    # `uvicorn app:app` (launchers, Docker) never goes through src/app_cli.py.
    import app as application

    async def nothing(*_args, **_kwargs):
        return 0

    monkeypatch.setattr(application, "_startup_event", nothing)
    monkeypatch.setattr(application, "_shutdown_event", nothing)
    monkeypatch.setattr(shutdown, "stop_runtime", nothing)
    monkeypatch.setattr(application.app.state, "_runtime_shutdown_task", None, raising=False)
    received = []

    def server_handler(signum, _frame):
        received.append(signum)

    original = signal.signal(signal.SIGTERM, server_handler)
    shutdown.reset()
    try:
        async with application.app.router.lifespan_context(application.app):
            signal.raise_signal(signal.SIGTERM)
            await asyncio.sleep(0)
            assert shutdown.is_shutting_down()
            assert received == [signal.SIGTERM]
        assert signal.getsignal(signal.SIGTERM) is server_handler
    finally:
        signal.signal(signal.SIGTERM, original)
        shutdown.reset()
