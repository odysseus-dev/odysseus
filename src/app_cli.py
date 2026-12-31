"""Direct ``python app.py`` server entrypoint.

This module is deliberately safe to replay as ``__mp_main__`` by Python's
spawn bootstrap. Application imports and server startup only happen in the
original CLI process.
"""

import asyncio
import os


def server_settings() -> tuple[str, int, int]:
    """(bind host, bind port, graceful-shutdown timeout) from the environment.

    Blank values fall back to the defaults: an empty ``APP_BIND`` reaching
    uvicorn would bind every interface instead of loopback, and an empty
    ``APP_PORT`` (common with ``${APP_PORT:-}``-style compose passthrough)
    crashed startup with a bare ``ValueError``.
    """
    bind_host = (os.getenv("APP_BIND") or "").strip() or "127.0.0.1"
    raw_port = (os.getenv("APP_PORT") or "").strip() or "7011"
    try:
        bind_port = int(raw_port)
    except ValueError:
        raise ValueError(f"APP_PORT must be an integer port, got {raw_port!r}") from None
    if not 1 <= bind_port <= 65535:
        raise ValueError(f"APP_PORT must be between 1 and 65535, got {bind_port}")
    raw_timeout = (os.getenv("ODYSSEUS_GRACEFUL_SHUTDOWN_TIMEOUT") or "").strip() or "900"
    try:
        timeout = int(raw_timeout)
    except ValueError:
        raise ValueError(
            "ODYSSEUS_GRACEFUL_SHUTDOWN_TIMEOUT must be an integer number "
            f"of seconds, got {raw_timeout!r}"
        ) from None
    if timeout < 0:
        raise ValueError(
            f"ODYSSEUS_GRACEFUL_SHUTDOWN_TIMEOUT must not be negative, got {timeout}"
        )
    return bind_host, bind_port, timeout


def start_server(application, begin_runtime_shutdown):
    """Run the ASGI application with the direct-launch server settings."""
    import uvicorn

    bind_host, bind_port, graceful_timeout = server_settings()

    # Give in-flight requests time to finish on SIGTERM instead of being cut
    # off mid-flight. Diffusion edits run 60-120 s; outpaint/extend can run up
    # to ~330 s (provider cap 900 s), so default the graceful window to 900 s.
    # systemd's TimeoutStopSec must exceed this (see the graceful-stop drop-in).
    #
    # We hook uvicorn's signal handler so a SIGTERM also flips src.shutdown:
    # SSE / streaming generators check it and end promptly, so an open browser
    # stream cannot stall a restart for the whole window. The long window stays
    # a safety net for genuine in-flight image ops.
    config = uvicorn.Config(
        application,
        host=bind_host,
        port=bind_port,
        log_level="info",
        timeout_graceful_shutdown=graceful_timeout,
    )
    server = uvicorn.Server(config)

    # uvicorn's capture_signals() wires SIGINT/SIGTERM to self.handle_exit, so
    # wrapping that method lets us set the shutdown flag before the normal exit
    # path runs (this uvicorn version has no install_signal_handlers kwarg).
    _uvicorn_handle_exit = server.handle_exit

    def _handle_shutdown_signal(signum, frame):
        # Defer shutdown until the loop can safely acquire the admission lock.
        asyncio.get_running_loop().call_soon_threadsafe(begin_runtime_shutdown)
        _uvicorn_handle_exit(signum, frame)

    server.handle_exit = _handle_shutdown_signal

    server.run()


def main():
    # Keep this import inside the guarded entrypoint: spawned workers replay
    # this module as __mp_main__ and must not import the application.
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import app

    start_server(app.app, app._begin_runtime_shutdown)


if __name__ == "__main__":
    main()
