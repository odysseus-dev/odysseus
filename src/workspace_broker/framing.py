"""Bound whole messages over an authenticated, ordered Unix packet channel."""
from __future__ import annotations

from struct import Struct

from .protocol import MAX_FRAME_BYTES, ProtocolError

MAX_PACKET_BYTES = 32 * 1024
_SEGMENT_MARKER = b"\xffOW2"
_HEADER = Struct("!4sI")


def frame_packets(frame: bytes):
    """Emit one short packet or a length record followed by fixed-size segments."""
    if type(frame) is not bytes or not 0 < len(frame) <= MAX_FRAME_BYTES:
        raise ProtocolError("Invalid broker frame length")
    if len(frame) <= MAX_PACKET_BYTES:
        yield frame
        return
    yield _HEADER.pack(_SEGMENT_MARKER, len(frame))
    view = memoryview(frame)
    for offset in range(0, len(view), MAX_PACKET_BYTES):
        yield view[offset:offset + MAX_PACKET_BYTES]


class FrameReader:
    """Collect exactly one message before passing bytes to the wire codec."""

    def __init__(self, limit: int):
        self._limit = limit
        self._remaining = None
        self._buffer = bytearray()

    def accept(self, packet: bytes) -> bytes | None:
        if not packet:
            if self._remaining is not None:
                raise ProtocolError("Broker connection closed during a segmented frame")
            raise EOFError("Broker connection closed")
        if len(packet) > MAX_PACKET_BYTES:
            raise ProtocolError("Broker packet exceeds bound")
        if self._remaining is None:
            if not packet.startswith(_SEGMENT_MARKER):
                if len(packet) > self._limit:
                    raise ProtocolError("Broker frame exceeds bound")
                return packet
            if len(packet) != _HEADER.size:
                raise ProtocolError("Malformed broker frame header")
            _, length = _HEADER.unpack(packet)
            if not MAX_PACKET_BYTES < length <= self._limit:
                raise ProtocolError("Segmented broker frame exceeds bound")
            self._remaining = length
            return None
        if len(packet) != min(self._remaining, MAX_PACKET_BYTES):
            raise ProtocolError("Incorrect broker frame segment length")
        self._buffer.extend(packet)
        self._remaining -= len(packet)
        if self._remaining == 0:
            return bytes(self._buffer)
        return None
