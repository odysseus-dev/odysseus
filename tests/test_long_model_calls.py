"""A slow local model may take its time, and is never asked to start over."""
import asyncio
import json

import pytest
from fastapi import HTTPException

from src import llm_core
from src.deep_research import DeepResearcher


class Server:
    """An OpenAI-compatible server on this machine that writes one word every ``pause`` seconds."""

    def __init__(self):
        self.words = ["The", " finished", " report"]
        self.pause = 0.0
        self.finish = "stop"
        self.failures = []
        self.requests = []

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/v1"
        return self

    async def __aexit__(self, *exc):
        self._server.close()

    async def _serve(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            length = next((int(line.split(":")[1]) for line in head.splitlines() if line.lower().startswith("content-length")), 0)
            body = json.loads(await reader.readexactly(length)) if length else {}
            if not head.startswith("POST"):
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            self.requests.append(body)
            if self.failures:
                writer.write(f"HTTP/1.1 {self.failures.pop(0)} Busy\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
                return
            if body.get("stream"):
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
                for word in self.words:
                    await asyncio.sleep(self.pause)
                    delta = word if isinstance(word, dict) else {"content": word}
                    self._event(writer, {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]})
                    await writer.drain()
                self._event(writer, {"choices": [{"index": 0, "delta": {}, "finish_reason": self.finish}]})
                writer.write(b"data: [DONE]\n\n")
            else:
                await asyncio.sleep(self.pause * len(self.words))
                text = json.dumps({"choices": [{"message": {"content": "".join(self.words)}}]}).encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(text), text))
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    @staticmethod
    def _event(writer, data):
        writer.write(f"data: {json.dumps(data)}\n\n".encode())

    async def ask(self, **options):
        return await llm_core.llm_call_async(
            self.url, "slow-model", [{"role": "user", "content": f"Write {len(self.requests)} {options}"}],
            max_tokens=100, **{"timeout": 1, **options})


@pytest.mark.asyncio
async def test_a_long_reply_is_not_cut_while_it_is_being_written():
    async with Server() as server:
        server.words, server.pause = [f"word{i} " for i in range(6)], 0.3
        assert await server.ask() == "word0 word1 word2 word3 word4 word5"
        assert len(server.requests) == 1


@pytest.mark.parametrize("url, options, streamed", [
    ("http://127.0.0.1:8000/v1", {}, True),
    ("http://192.168.1.20:8000/v1", {}, True),
    ("http://127.0.0.1:8000/v1", {"stream": False}, False),
    ("https://api.example.com/v1", {}, False),
    ("https://api.example.com/v1", {"stream": True}, True),
])
def test_self_hosted_servers_are_read_as_they_write(monkeypatch, url, options, streamed):
    async def events(*args, **kwargs):
        yield 'data: {"delta": "streamed"}\n\ndata: [DONE]\n\n'

    async def post(client, url, headers, **kwargs):
        body = {"choices": [{"message": {"content": "at once"}}]}
        return llm_core.httpx.Response(200, json=body, request=llm_core.httpx.Request("POST", url))

    monkeypatch.setattr(llm_core, "stream_llm", events)
    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware_async", post)
    monkeypatch.setattr(llm_core, "get_context_length", lambda url, model: 8192)
    text = asyncio.run(llm_core.llm_call_async(url, "m", [{"role": "user", "content": f"{url} {options}"}], **options))
    assert text == ("streamed" if streamed else "at once")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_a_silent_model_is_asked_once(stream):
    async with Server() as server:
        server.pause = 3
        with pytest.raises(HTTPException) as stopped:
            await server.ask(stream=stream)
        assert stopped.value.status_code == 504
        assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_a_busy_server_is_asked_again():
    async with Server() as server:
        server.failures = [503]
        assert await server.ask(stream=True) == "The finished report"
        assert len(server.requests) == 2


@pytest.mark.asyncio
async def test_only_the_answer_is_returned():
    async with Server() as server:
        server.words = [{"reasoning_content": "Let me think."}, "<think>More", " thinking</think>", "The answer"]
        assert await server.ask(stream=True) == "The answer"


@pytest.mark.asyncio
async def test_a_reply_that_reached_its_limit_is_kept():
    """As without streaming: most of a report is better than none."""
    async with Server() as server:
        server.finish = "length"
        assert await server.ask(stream=True) == "The finished report"


@pytest.mark.asyncio
async def test_a_model_that_only_thought_is_not_asked_again():
    async with Server() as server:
        server.words, server.finish = [{"reasoning_content": "Hmm. "}] * 3, "length"
        assert await server.ask() == ""
        assert len(server.requests) == 1


@pytest.mark.asyncio
async def test_reports_are_read_as_they_are_written():
    async with Server() as server:
        server.words = ["## Report\n"] + [f"Finding {i} is new. " for i in range(450)]
        researcher = DeepResearcher(llm_endpoint=server.url, llm_model="slow-model")
        await researcher._synthesize("Q?", [], "")
        final = await researcher._final_report("Q?", "draft")
        assert final.startswith("## Report")
        assert [request.get("stream") for request in server.requests] == [True, True]
