"""Have a freshly launched model read the tools and instructions every chat starts with, so the first message does not wait for them."""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar

warming_up: ContextVar[bool] = ContextVar('first_prompt_warm_up', default=False)
_running: dict[tuple[str, str], tuple[list, asyncio.Event]] = {}


def warm_up_request(request):
    """The part of `request` that does not depend on what the user asked."""
    system = request['messages'][0]
    warm = {**request, 'max_tokens': 1, 'messages': [
        {**system, 'content': system['content'].split('\nCurrent request focus:')[0]},
        {'role': 'user', 'content': 'Hi'},
    ]}
    warm.pop('tool_choice', None)
    return warm


@asynccontextmanager
async def warm_up_running(endpoint_url, model, request):
    key, done = (endpoint_url, model), asyncio.Event()
    _running[key] = (list(request.get('tools') or []), done)
    try:
        yield
    finally:
        done.set()
        if _running.get(key, (None, None))[1] is done:
            del _running[key]


async def wait_for_warm_up(endpoint_url, model, request):
    """Let a warm-up that is reading the same tools finish instead of making the model read them twice at once."""
    running = _running.get((endpoint_url, model))
    if running and running[0] == (request.get('tools') or []):
        await running[1].wait()
