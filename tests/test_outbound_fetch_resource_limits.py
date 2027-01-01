"""Runtime regressions for bounded DNS-pinned outbound response handling."""

from __future__ import annotations

import gzip
import http.server
import ipaddress
import threading
import zlib
from contextlib import closing

import httpcore
import httpx
import pytest

from src import outbound_fetch


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path == "/valid":
            body = b"valid response"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/compressed":
            body = gzip.compress(b"z" * 8192)
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/no-length":
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for _ in range(2048):
                    self.wfile.write(b"x" * 512)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                self.server.client_disconnected.set()
            self.close_connection = True
            return
        if self.path == "/chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b"4\r\ntext\r\n")
            except (BrokenPipeError, ConnectionResetError):
                self.server.client_disconnected.set()
            return
        self.send_error(404)

    def log_message(self, _format, *args):
        return


@pytest.fixture
def local_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.client_disconnected = threading.Event()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _local_fetch(server, path: str, cap: int):
    port = server.server_address[1]
    return outbound_fetch._get_public_url(
        f"http://runtime.test:{port}{path}",
        headers={},
        timeout=5,
        max_bytes=cap,
        resolve_public_ips=lambda _url: [ipaddress.ip_address("127.0.0.1")],
        transport_factory=outbound_fetch._PinnedTransport,
    )


def test_local_runtime_valid_and_missing_length_responses_are_bounded(local_server):
    valid = _local_fetch(local_server, "/valid", 1024)
    assert valid.content == b"valid response"
    assert valid.truncated is False

    oversized = _local_fetch(local_server, "/no-length", 1024)
    assert oversized.content == b"x" * 1024
    assert oversized.truncated is True
    assert oversized.declared_bytes is None
    assert local_server.client_disconnected.wait(timeout=2)


def test_local_runtime_compressed_response_uses_decoded_budget(local_server):
    response = _local_fetch(local_server, "/compressed", 1024)
    assert response.content == b"z" * 1024
    assert response.truncated is True
    assert response.declared_bytes == len(gzip.compress(b"z" * 8192))


def test_local_runtime_closes_chunked_response_without_a_final_chunk(local_server):
    response = _local_fetch(local_server, "/chunked", 128)
    assert response.content == b"text" * 32
    assert response.truncated
    assert response.declared_bytes is None
    assert local_server.client_disconnected.wait(timeout=2)


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
def test_compressed_decoder_limits_output_before_allocation(monkeypatch, encoding):
    plain = b"x" * 256
    if encoding == "gzip":
        compressed = gzip.compress(b"start") + gzip.compress(plain)
        expected = b"start" + plain
    else:
        window = -zlib.MAX_WBITS if encoding == "raw-deflate" else zlib.MAX_WBITS
        encoder = zlib.compressobj(wbits=window)
        compressed = encoder.compress(plain) + encoder.flush()
        expected = plain
    wire_encoding = "deflate" if encoding == "raw-deflate" else encoding
    original = zlib.decompressobj
    limits = []

    class ObservedDecoder:
        def __init__(self, window):
            self.decoder = original(window)

        def __getattr__(self, name):
            return getattr(self.decoder, name)

        def decompress(self, data, max_length):
            limits.append(max_length)
            return self.decoder.decompress(data, max_length)

    monkeypatch.setattr(zlib, "decompressobj", ObservedDecoder)
    for cap in (16, len(expected), len(expected) + 10):
        body = _TrackingCoreStream([compressed[:1], compressed[1:]])
        response = httpx.Response(
            200, stream=outbound_fetch._PinnedResponseStream(body, "http://example.test/")
        )
        with closing(response):
            read = b"".join(outbound_fetch._iter_bounded_body(response, wire_encoding, cap))
        assert read == expected[: cap + 1]
        assert len(limits) >= 1
        assert all(0 < limit <= cap + 1 for limit in limits)
        limits.clear()


def _bounded_read(chunks, encoding="gzip", cap=1024):
    body = _TrackingCoreStream(chunks)
    url = "http://example.test/"
    response = httpx.Response(
        200, request=httpx.Request("GET", url),
        stream=outbound_fetch._PinnedResponseStream(body, url),
    )
    with closing(response):
        return b"".join(outbound_fetch._iter_bounded_body(response, encoding, cap)), body


@pytest.mark.parametrize(
    "trailer",
    [b"\x00" * 8, b"not gzip", b"\x1f", b"\x1f" + b"\x00" * 4],
    ids=["zero-padding", "garbage", "lone-magic-byte", "half-magic"],
)
@pytest.mark.parametrize("split", [False, True], ids=["one-chunk", "split"])
def test_gzip_bytes_after_last_member_are_ignored_like_httpx(trailer, split):
    plain = b"payload " * 32
    member = gzip.compress(plain)
    chunks = [member, trailer] if split else [member + trailer]
    read, _body = _bounded_read(chunks)
    assert read == plain


def test_gzip_trailing_garbage_stops_reading_the_body():
    plain = b"payload"
    read, body = _bounded_read([gzip.compress(plain) + b"junk", b"more junk", b"and more"])
    assert read == plain
    assert body.reads == 1


def test_gzip_corrupt_second_member_still_fails():
    member = gzip.compress(b"first")
    with pytest.raises(httpx.DecodingError):
        _bounded_read([member + b"\x1f\x8b" + b"\xff" * 16])


@pytest.mark.parametrize("encoding", ["br", "zstd", "gzip, deflate"])
def test_unbounded_codecs_are_rejected_before_body_reads(encoding):
    body = _TrackingCoreStream([b"unused"])
    url = "http://example.test/"
    response = httpx.Response(
        200, request=httpx.Request("GET", url),
        stream=outbound_fetch._PinnedResponseStream(body, url),
    )
    with pytest.raises(httpx.DecodingError, match="Unsupported response content encoding"):
        list(outbound_fetch._iter_bounded_body(response, encoding, 16))
    assert body.reads == 0


class _TrackingCoreStream:
    def __init__(self, chunks, failure=None):
        self.chunks = chunks
        self.failure = failure
        self.reads = 0
        self.closed = False

    def __iter__(self):
        for chunk in self.chunks:
            self.reads += 1
            yield chunk
        if self.failure is not None:
            raise self.failure

    def close(self):
        self.closed = True


class _Pool:
    def __init__(self, stream):
        self.stream = stream

    def handle_request(self, _request):
        return httpcore.Response(200, headers=[], content=self.stream)

    def close(self):
        return None


def test_pinned_transport_does_not_prebuffer_and_closes_on_raw_cap(monkeypatch):
    monkeypatch.setattr(outbound_fetch, "WEB_FETCH_HARD_MAX_BYTES", 10)
    core_stream = _TrackingCoreStream([b"123456", b"789012"])
    transport = outbound_fetch._PinnedTransport(ipaddress.ip_address("127.0.0.1"))
    transport._pool = _Pool(core_stream)

    response = transport.handle_request(httpx.Request("GET", "http://example.test/data"))
    assert core_stream.reads == 0
    with pytest.raises(outbound_fetch.BodyTooLargeError):
        b"".join(response.iter_raw())
    assert core_stream.reads == 2
    assert core_stream.closed is True


def test_pinned_transport_maps_read_failures_and_closes_stream():
    core_stream = _TrackingCoreStream([b"ok"], httpcore.ReadError("broken"))
    transport = outbound_fetch._PinnedTransport(ipaddress.ip_address("127.0.0.1"))
    transport._pool = _Pool(core_stream)
    response = transport.handle_request(httpx.Request("GET", "http://example.test/data"))

    with pytest.raises(httpx.ReadError):
        b"".join(response.iter_raw())
    assert core_stream.closed is True
