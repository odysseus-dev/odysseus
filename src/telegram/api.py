"""Client for the Telegram Bot API.

Telegram wants the bot token in the address of every request. httpx logs
addresses and puts them in its errors, so the token is added below httpx, in
the transport. Errors from here never carry the address or Telegram's own text.
"""

from __future__ import annotations

import re

import httpx

from src import constants
from src.telegram.errors import TelegramError

_TOKEN = re.compile(r"\d{5,20}:[A-Za-z0-9_-]{30,100}")
_METHOD = re.compile(r"[A-Za-z]+")


def require_token(value: str) -> str:
    token = (value or "").strip()
    if not _TOKEN.fullmatch(token):
        raise TelegramError("This is not a bot token. Copy the whole token that BotFather sent you.")
    return token


class _TokenTransport(httpx.AsyncBaseTransport):
    def __init__(self, token: str):
        self._token = token
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url.copy_with(path=f"/bot{self._token}{request.url.path}")
        return await self._inner.handle_async_request(httpx.Request(
            request.method, url, headers=request.headers, stream=request.stream, extensions=request.extensions))

    async def aclose(self) -> None:
        await self._inner.aclose()


def _refusal(code: int, answer: dict) -> TelegramError:
    if code in (401, 404):
        return TelegramError("Telegram does not accept this bot token.", kind="token")
    if code == 409:
        return TelegramError("Another program or a webhook is already using this bot. Make a new bot for Odysseus.", kind="conflict")
    if code == 429:
        parameters = answer.get("parameters")
        wait = parameters.get("retry_after") if isinstance(parameters, dict) else None
        return TelegramError("Telegram asks to wait before the next request.", kind="wait",
                             retry_after=wait if isinstance(wait, int) and wait > 0 else 1)
    if code >= 500:
        return TelegramError("Telegram has a problem right now.", kind="network")
    return TelegramError("Telegram refused the request.", kind="refused")


class BotApi:
    def __init__(self, token: str):
        self._http = httpx.AsyncClient(
            base_url=constants.TELEGRAM_API_BASE, transport=_TokenTransport(require_token(token)),
            timeout=httpx.Timeout(20, connect=10))

    async def __aenter__(self) -> "BotApi":
        return self

    async def __aexit__(self, *_exc) -> None:
        await self._http.aclose()

    async def call(self, method: str, *, read_timeout: float = 20, **fields):
        if not _METHOD.fullmatch(method):
            raise ValueError("Unknown Bot API method")
        try:
            response = await self._http.post(
                f"/{method}", json=fields, timeout=httpx.Timeout(read_timeout, connect=10))
            answer = response.json()
        except httpx.ConnectError:
            raise TelegramError("Telegram cannot be reached.", kind="network") from None
        except (httpx.HTTPError, ValueError):
            # The request may have arrived, so the caller must not repeat a send.
            raise TelegramError("Telegram did not answer properly.", kind="unclear") from None
        if response.is_success and isinstance(answer, dict) and answer.get("ok") is True:
            return answer.get("result")
        raise _refusal(response.status_code, answer if isinstance(answer, dict) else {})
