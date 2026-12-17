"""A valid API token must authenticate through the real auth middleware (#7486).

Drives the public HTTP flow end to end: create the admin, sign in, mint a token
through /api/tokens, then call an API route with it as a bearer token.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap


ROOT = Path(__file__).resolve().parents[1]


def test_a_minted_api_token_authenticates_a_bearer_request(tmp_path):
    env = os.environ.copy()
    env.update({
        "AUTH_ENABLED": "true",
        "CHROMADB_CONNECT_TIMEOUT": "0.01",
        "CHROMADB_HOST": "127.0.0.1",
        "CHROMADB_PORT": "9",
        "DATABASE_URL": f"sqlite:///{tmp_path / 'app.db'}",
        "LOCALHOST_BYPASS": "false",
        "ODYSSEUS_DATA_DIR": str(tmp_path),
        "ODYSSEUS_DISABLE_MCP": "1",
        "OPENAI_API_KEY": "",
        "PYTHONPATH": str(ROOT),
        "PYTHON_DOTENV_DISABLED": "1",
    })
    probe = textwrap.dedent(
        """
        import json

        from starlette.testclient import TestClient

        import app as app_module

        client = TestClient(app_module.app, base_url="https://testserver")
        credentials = {"username": "admin", "password": "correct-horse-battery-9"}
        setup = client.post("/api/auth/setup", json=credentials)
        login = client.post("/api/auth/login", json=credentials)
        minted = client.post("/api/tokens", data={"name": "probe"})
        token = minted.json()["token"]

        anonymous = TestClient(app_module.app, base_url="https://testserver")
        valid = anonymous.get("/api/companion/ping", headers={"Authorization": "Bearer " + token})
        wrong = anonymous.get(
            "/api/companion/ping", headers={"Authorization": "Bearer ody_" + "x" * 43}
        )
        print("RESULT=" + json.dumps({
            "setup": setup.status_code,
            "login": login.status_code,
            "minted": minted.status_code,
            "valid": [valid.status_code, valid.json()],
            "wrong": [wrong.status_code, wrong.json()],
        }, sort_keys=True))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    result_line = next(
        (line for line in result.stdout.splitlines() if line.startswith("RESULT=")),
        None,
    )
    assert result_line is not None, result.stdout
    payload = json.loads(result_line.removeprefix("RESULT="))

    assert (payload["setup"], payload["login"], payload["minted"]) == (200, 200, 200)
    assert payload["valid"][0] == 200, payload["valid"]
    assert payload["valid"][1].get("auth") == "token"
    assert payload["wrong"] == [401, {"error": "Invalid API token"}]
