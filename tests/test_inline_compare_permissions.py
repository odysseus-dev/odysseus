"""Integration tests proving inline compare obeys the same model permissions as normal chat.

Exercises the exact HTTP request sequence issued by static/js/inlineCompare.js:
  1. POST /api/session (name="[CMP] Inline compare", skip_validation="true", ...)
  2. POST /api/session/{sid}/inject_messages
  3. POST /api/chat_stream (mode="chat", compare_mode="true", use_rag="false", no_memory="true")
  4. DELETE /api/session/{sid}
"""

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

PROBE = r'''
import asyncio, json, sys
from unittest.mock import MagicMock
sys.modules["fastembed"] = MagicMock()
import httpx
import app
import src.llm_core as llm_core
from core.database import ModelEndpoint, SessionLocal

accounts = app.app.state.auth_manager
asked = []

assert accounts.setup("alice", "alice-password-1234")
assert accounts.create_user("bob", "bob-password-12345", is_admin=False)
accounts.set_privileges("bob", {"allowed_models": ["cheap-mini"], "allowed_models_restricted": True})
assert accounts.create_user("dora", "dora-password-12345", is_admin=False)
accounts.set_privileges("dora", {"allowed_models": [], "allowed_models_restricted": True})

SHARED_URL = "http://10.9.9.9:8000/v1"
PRIVATE_URL = "http://10.9.9.10:8000/v1"

def provider(request):
    body = json.loads(request.content or b"{}")
    if body.get("model"):
        asked.append(body["model"])
    event = json.dumps({"choices": [{"delta": {"content": "Compared reply"}, "index": 0}]})
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text=f"data: {event}\n\ndata: [DONE]\n\n",
    )

llm_core._new_http_client = lambda **_opts: httpx.AsyncClient(transport=httpx.MockTransport(provider))

with SessionLocal() as db:
    db.add(ModelEndpoint(
        id="shared-ep",
        name="Shared",
        base_url=SHARED_URL,
        is_enabled=True,
        owner=None,
        api_key="k-shared",
        cached_models=json.dumps(["forbidden-opus", "cheap-mini"]),
    ))
    db.add(ModelEndpoint(
        id="alice-private-ep",
        name="Alice Private",
        base_url=PRIVATE_URL,
        is_enabled=True,
        owner="alice",
        api_key="k-alice",
        cached_models=json.dumps(["cheap-mini"]),
    ))
    db.commit()

def browser():
    transport = httpx.ASGITransport(app=app.app, raise_app_exceptions=False, client=("203.0.113.9", 1234))
    return httpx.AsyncClient(transport=transport, base_url="http://test", timeout=30)

async def run_inline_compare(client, *, model, endpoint_id="", endpoint_url=SHARED_URL + "/chat/completions"):
    asked.clear()
    llm_core._response_cache.clear()
    form = {
        "name": "[CMP] Inline compare",
        "endpoint_url": endpoint_url,
        "model": model,
        "skip_validation": "true",
    }
    if endpoint_id:
        form["endpoint_id"] = endpoint_id
    r_sess = await client.post("/api/session", data=form)
    if r_sess.status_code != 200:
        return {"stage": "session", "status": r_sess.status_code, "detail": r_sess.text[:200], "asked": list(asked)}
    sid = r_sess.json()["id"]
    try:
        r_seed = await client.post(
            f"/api/session/{sid}/inject_messages",
            json={"messages": [{"role": "user", "content": "Earlier"}, {"role": "assistant", "content": "Ok"}]},
        )
        assert r_seed.status_code == 200, r_seed.text
        r_stream = await client.post(
            "/api/chat_stream",
            data={
                "session": sid,
                "message": "Compare this turn",
                "mode": "chat",
                "compare_mode": "true",
                "use_rag": "false",
                "no_memory": "true",
            },
        )
        return {
            "stage": "stream",
            "status": r_stream.status_code,
            "detail": r_stream.text[:300],
            "asked": list(asked),
        }
    finally:
        r_del = await client.delete(f"/api/session/{sid}")
        assert r_del.status_code == 200, r_del.text

async def main():
    results = {}
    async with browser() as bob, browser() as dora:
        assert (await bob.post("/api/auth/login", json={"username": "bob", "password": "bob-password-12345"})).status_code == 200
        assert (await dora.post("/api/auth/login", json={"username": "dora", "password": "dora-password-12345"})).status_code == 200

        results["bob_allowed"] = await run_inline_compare(bob, model="cheap-mini", endpoint_id="shared-ep")
        results["bob_disallowed"] = await run_inline_compare(bob, model="forbidden-opus", endpoint_id="shared-ep")
        results["bob_raw_url"] = await run_inline_compare(bob, model="cheap-mini", endpoint_id="", endpoint_url="http://10.9.9.9:8000/v1/chat/completions")
        results["bob_other_owner_ep"] = await run_inline_compare(bob, model="cheap-mini", endpoint_id="alice-private-ep")
        results["dora_blocked_all"] = await run_inline_compare(dora, model="cheap-mini", endpoint_id="shared-ep")

    print(json.dumps(results))

asyncio.run(main())
'''


def test_inline_compare_enforces_model_and_endpoint_permissions(tmp_path):
    env = {
        **os.environ,
        "ODYSSEUS_BROWSER_AUTO_INSTALL": "0",
        "ODYSSEUS_DATA_DIR": str(tmp_path),
        "DATABASE_URL": f"sqlite:///{tmp_path / 'app.db'}",
        "ODYSSEUS_SECRET_KEY": "test-inline-compare-secret-key",
        "PYTHONPATH": str(REPO),
    }
    res = subprocess.run(
        [sys.executable, "-c", PROBE],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    results = json.loads(lines[-1])

    assert results["bob_allowed"]["stage"] == "stream"
    assert results["bob_allowed"]["status"] == 200
    assert results["bob_allowed"]["asked"] == ["cheap-mini"]

    assert results["bob_disallowed"]["stage"] == "stream"
    assert results["bob_disallowed"]["status"] == 403
    assert "not allowed" in results["bob_disallowed"]["detail"].lower()
    assert results["bob_disallowed"]["asked"] == []

    assert results["bob_raw_url"]["stage"] == "session"
    assert results["bob_raw_url"]["status"] == 403
    assert results["bob_raw_url"]["asked"] == []

    assert results["bob_other_owner_ep"]["stage"] == "session"
    assert results["bob_other_owner_ep"]["status"] == 400
    assert results["bob_other_owner_ep"]["asked"] == []

    assert results["dora_blocked_all"]["stage"] == "stream"
    assert results["dora_blocked_all"]["status"] == 403
    assert results["dora_blocked_all"]["asked"] == []
