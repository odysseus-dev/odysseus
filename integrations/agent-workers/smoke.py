"""Opt-in Docker smoke test. Creates and then removes its own fresh guestbook."""

import asyncio
import secrets

from workers import start, delete, worker_call, worker_tools


async def probe(workspace):
    tools = {t["name"] for t in await worker_tools(workspace)}

    async def call(name, **kwargs):
        matches = [t for t in tools if t == name or t.endswith("_" + name)]
        if len(matches) != 1:
            raise RuntimeError(f"Cannot identify {name} in {sorted(tools)}")
        result = await worker_call(workspace, matches[0], kwargs)
        text = "\n".join(getattr(block, "text", "") for block in result.content)
        if result.isError:
            raise RuntimeError(f"{name} failed: {text[:300]}")
        return text

    await call("browser_navigate", url="http://app.test:8000/")
    if "Guestbook" not in await call("browser_get_text"):
        raise RuntimeError("The browser did not reach the guestbook")
    note = "check-" + secrets.token_hex(6)
    await call("browser_evaluate", script=(
        "() => { "
        f"document.querySelector('#note').value='{note}';"
        "setTimeout(() => document.querySelector('button').click(), 50); return true; }"
    ))
    for _ in range(12):
        await asyncio.sleep(0.5)
        if note in await call("browser_get_text"):
            break
    else:
        raise RuntimeError("The submitted note did not appear in Chromium")
    shells = await worker_tools(workspace, "sandbox_execute_bash")
    fields = shells[0]["input"]["properties"] if shells else {}
    command_key = "command" if "command" in fields else "cmd"
    response = await call("sandbox_execute_bash", **{
        command_key: "curl -fsS http://app.test:8000/notes.json"
    })
    if note not in response:
        raise RuntimeError("The worker shell did not find the browser's note")
    print("Browser form submission and worker shell readback passed.")


if __name__ == "__main__":
    print("Starting a temporary guestbook with Docker. This may pull several GB.", flush=True)
    demo = start("guestbook")
    print(demo["workspace"], demo["viewer"], flush=True)
    try:
        asyncio.run(probe(demo["workspace"]))
    finally:
        delete(demo["workspace"])
        print("Removed the temporary workspace.")
