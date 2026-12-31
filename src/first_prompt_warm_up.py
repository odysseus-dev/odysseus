"""Have a freshly launched model read the tools and instructions every chat starts with, so the first message does not wait for them."""
import asyncio
import hashlib
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar

import httpx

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


class SavedStart:
    """The start of a chat as llama-server read it, kept beside the model so the next launch loads it in a second.

    Needs a server started with --slot-save-path; with any other server nothing happens.
    """

    def __init__(self, client, endpoint_url, headers):
        self._client, self._headers = client, headers or {}
        self._server = endpoint_url.split('/v1/')[0]
        self._action = self._file = None

    async def _slot(self, action):
        reply = await self._client.post(
            f'{self._action}?action={action}', headers=self._headers, json={'filename': self._file}, timeout=60)
        return reply.status_code == 200

    async def load(self, request):
        """Load the saved start and tie `request` to the place it was loaded into."""
        try:
            model = (await self._client.get(f'{self._server}/props', headers=self._headers, timeout=5)).json()['model_path']
            slots = (await self._client.get(f'{self._server}/slots', headers=self._headers, timeout=5)).json()
            # Lists with and without web tools alternate in Chat mode, so each gets its own slot and file. The other slots are for messages.
            web = any(tool['function']['name'] == 'web_search' for tool in request.get('tools') or [])
            if len(slots) < 3 or slots[int(web)]['is_processing']:
                return
            request['id_slot'] = slot = slots[int(web)]['id']
            name = hashlib.sha256(re.split(r'[\\/]', model)[-1].encode()).hexdigest()[:12]
            self._file = f"chat-start-{name}-{'web' if web else 'plain'}.state"
            self._action = f'{self._server}/slots/{slot}'
            # The first request in a slot switches the adapter on, which empties the slot: send one before loading.
            await self._client.post(
                f'{self._server}/completion', headers=self._headers, timeout=60,
                json={'prompt': 'x', 'n_predict': 1, 'id_slot': slot},
            )
            await self._slot('restore')
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            pass

    async def save(self, reply):
        """Save the start again when the model had to read much of it."""
        read = re.findall(rb'"prompt_n"\s*:\s*(\d+)', reply)
        if not self._action or not read or int(read[-1]) < 1000:
            return
        try:
            await self._slot('save')
        except httpx.HTTPError:
            pass
