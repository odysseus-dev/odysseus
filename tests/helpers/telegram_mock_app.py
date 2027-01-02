"""Run Odysseus with a mock Telegram and a mock model, to try the bot by hand.

    python -m tests.helpers.telegram_mock_app [--port 7392] [--telegram-port 7393] [--data FOLDER]

Open both printed addresses. In Odysseus, save the printed bot token, turn the bot
on and make a link. Then send the shown /start command on the mock Telegram page.
"""
import argparse
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=7392)
    parser.add_argument("--telegram-port", type=int, default=7393)
    parser.add_argument("--data", help="folder to keep the data in (default: a new temporary folder)")
    parser.add_argument("--no-login", action="store_true", help="run with sign-in turned off")
    options = parser.parse_args()
    data = Path(options.data or tempfile.mkdtemp(prefix="odysseus-telegram-mock-")).resolve()
    data.mkdir(parents=True, exist_ok=True)
    # Set before the app is imported: it reads these once. Nothing of a real installation is used.
    os.environ.update(ODYSSEUS_DATA_DIR=str(data), DATABASE_URL=f"sqlite:///{(data / 'app.db').as_posix()}",
                      AUTH_ENABLED="false" if options.no_login else "true", CHROMADB_PORT="7399")
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))

    import uvicorn

    from src import constants, settings
    from tests.helpers.telegram_mock import TOKEN, TelegramMock

    mock = TelegramMock(options.telegram_port)
    constants.TELEGRAM_API_BASE = mock.url

    import app  # noqa: F401 - creates the tables
    from core.database import ModelEndpoint, SessionLocal

    with SessionLocal() as db:
        if db.get(ModelEndpoint, "mock") is None:
            db.add(ModelEndpoint(id="mock", name="Mock model", base_url=f"{mock.url}/v1", is_enabled=True,
                                 cached_models='["mock-model"]'))
            db.commit()
    settings.save_settings({**settings.load_settings(), "default_endpoint_id": "mock", "default_model": "mock-model"})
    print(f"Odysseus:      http://127.0.0.1:{options.port}\nMock Telegram: {mock.url}\n"
          f"Bot token:     {TOKEN}\nData:          {data}", flush=True)
    uvicorn.run(app.app, host="127.0.0.1", port=options.port, log_level="warning")


if __name__ == "__main__":
    main()
