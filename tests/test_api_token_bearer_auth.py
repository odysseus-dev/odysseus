"""A valid API token must authenticate through the real auth middleware (#7486)."""

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap


ROOT = Path(__file__).resolve().parents[1]


def test_real_auth_middleware_accepts_a_valid_api_token(tmp_path):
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
        import asyncio
        import json

        import bcrypt
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        import app as app_module

        RAW_TOKEN = "ody_" + "a" * 43
        GENERATION = "created-1"


        class _AuthManager:
            is_configured = True
            users = {"alice": {}}

            @staticmethod
            def get_session_identity(_token):
                return None

            @staticmethod
            def get_user_created_stamp(_name):
                return GENERATION


        async def _request(authorization):
            manager = _AuthManager()
            app_module.auth_manager = manager
            app_module.app.state.auth_manager = manager
            app_module.app.state._token_cache_dirty = False
            app_module._token_cache = {
                RAW_TOKEN[:8]: [
                    ("tok-1", bcrypt.hashpw(RAW_TOKEN.encode(), bcrypt.gensalt(4)).decode(), "alice", ["chat"], GENERATION),
                ],
            }
            seen = []

            async def endpoint(request):
                seen.append((request.state.api_token, request.state.api_token_owner))
                return JSONResponse({"reached": True})

            downstream = Starlette(routes=[Route("/api/models", endpoint)])
            middleware = app_module.AuthMiddleware(downstream)
            scope = {
                "type": "http",
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/api/models",
                "raw_path": b"/api/models",
                "root_path": "",
                "query_string": b"",
                "headers": [(b"authorization", authorization.encode())],
                "client": ("192.0.2.10", 4321),
                "server": ("testserver", 80),
                "app": downstream,
            }
            sent = []
            request_sent = False

            async def receive():
                nonlocal request_sent
                if request_sent:
                    return {"type": "http.disconnect"}
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                sent.append(message)

            await middleware(scope, receive, send)
            start = next(m for m in sent if m["type"] == "http.response.start")
            return {"status": start["status"], "seen": seen}


        async def main():
            valid = await _request("Bearer " + RAW_TOKEN)
            wrong = await _request("Bearer ody_" + "b" * 43)
            print("RESULT=" + json.dumps({"valid": valid, "wrong": wrong}, sort_keys=True))


        asyncio.run(main())
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    result_line = next(
        (line for line in result.stdout.splitlines() if line.startswith("RESULT=")),
        None,
    )
    assert result_line is not None, result.stdout
    payload = json.loads(result_line.removeprefix("RESULT="))

    assert payload["valid"] == {"status": 200, "seen": [[True, "alice"]]}
    assert payload["wrong"] == {"status": 401, "seen": []}
