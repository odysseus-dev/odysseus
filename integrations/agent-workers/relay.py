# Agent Workers stdio relay
"""Copy MCP messages between Odysseus and the adjacent local socket."""

import os
from pathlib import Path
import socket
import sys
from threading import Thread


def forward(peer, source, target):
    def send():
        try:
            while chunk := os.read(source, 65536):
                peer.sendall(chunk)
            peer.shutdown(socket.SHUT_WR)
        except OSError:
            # The host might have closed the session first.
            pass

    Thread(target=send, daemon=True).start()
    while chunk := peer.recv(65536):
        block = memoryview(chunk)
        while block:
            block = block[os.write(target, block):]


if __name__ == "__main__":
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.connect(str(Path(__file__).with_name("mcp.sock")))
            forward(peer, sys.stdin.fileno(), sys.stdout.fileno())
    except OSError as exc:
        sys.exit(f"Agent Workers relay failed ({exc}). Check agent-workers-mcp.socket on the host.")
