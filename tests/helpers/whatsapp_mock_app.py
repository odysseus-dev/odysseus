"""Run Odysseus with a mock in place of WhatsApp, to try the window by hand.

    python -m tests.helpers.whatsapp_mock_app [--port 7391] [--data FOLDER]

It starts no Node.js and contacts no WhatsApp server. Every account shows a code
for a few seconds, connects by itself, and gets an answer to each message sent.
"""
import argparse
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MOCK = Path(__file__).with_name("fake_whatsapp_bridge.py")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=7391)
    parser.add_argument("--data", help="folder to keep the data in (default: a new temporary folder)")
    options = parser.parse_args()
    data = Path(options.data or tempfile.mkdtemp(prefix="odysseus-whatsapp-mock-")).resolve()
    data.mkdir(parents=True, exist_ok=True)
    # Set before the app is imported: it reads these once. Nothing of a real installation is used.
    os.environ.update(ODYSSEUS_DATA_DIR=str(data), DATABASE_URL=f"sqlite:///{(data / 'app.db').as_posix()}",
                      AUTH_ENABLED="true", CHROMADB_PORT="7399")
    os.chdir(ROOT)

    import uvicorn

    from src import settings
    from src.whatsapp import bridge

    bridge.node_command = lambda: [sys.executable, str(MOCK), "15550100001", "Ann Example", "15550100002", "--by-hand"]
    settings.save_features({**settings.load_features(), "whatsapp": True})
    print(f"Mock WhatsApp: http://127.0.0.1:{options.port}  data: {data}", flush=True)
    uvicorn.run("app:app", host="127.0.0.1", port=options.port, log_level="warning")


if __name__ == "__main__":
    main()
