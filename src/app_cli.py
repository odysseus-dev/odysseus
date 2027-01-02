"""Direct ``python app.py`` server entrypoint.

This module is deliberately safe to replay as ``__mp_main__`` by Python's
spawn bootstrap. Application imports and server startup only happen in the
original CLI process.
"""

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import FastAPI


def start_server(application: "FastAPI") -> None:
    """Run the ASGI application with the direct-launch server settings."""
    import uvicorn

    bind_host = os.getenv("APP_BIND", "127.0.0.1")
    bind_port = int(os.getenv("APP_PORT", "7011"))

    # Give in-flight requests time to finish on SIGTERM instead of being cut
    # off mid-flight. Diffusion edits run 60-120 s; outpaint/extend can run up
    # to ~330 s (provider cap 900 s), so default the graceful window to 900 s.
    # systemd's TimeoutStopSec must exceed this (see the graceful-stop drop-in).
    # Open streams end at the signal (shutdown.on_stop_signal), so this long
    # window stays a safety net for genuine in-flight image ops.
    config = uvicorn.Config(
        application,
        host=bind_host,
        port=bind_port,
        log_level="info",
        timeout_graceful_shutdown=int(os.getenv("ODYSSEUS_GRACEFUL_SHUTDOWN_TIMEOUT", "900") or 900),
    )
    uvicorn.Server(config).run()


def main():
    # Keep this import inside the guarded entrypoint: spawned workers replay
    # this module as __mp_main__ and must not import the application.
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import app

    start_server(app.app)


if __name__ == "__main__":
    main()
