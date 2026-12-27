"""Single-flight runtime exchange on a provisioned private broker channel."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import errno
import math
import socket
from typing import TYPE_CHECKING, TypeVar

from .framing import FrameReader, MAX_PACKET_BYTES, frame_packets
from .protocol import MAX_FRAME_BYTES

if TYPE_CHECKING:
    from .protocol import PatchAdmission, RevisionBarrier, Settlement, StatusQuery, TargetReadQuery, TargetReadReply, TargetSealQuery, TargetSealReply

Reply = TypeVar("Reply")


class BrokerUnavailable(RuntimeError):
    """The client did not send any part of this exchange."""


class BrokerOutcomeUnknown(RuntimeError):
    """An exchange may have entered the broker and requires status recovery."""


class WorkspaceBrokerClient:
    def __init__(self, channel: socket.socket, *, max_frame_bytes: int, timeout: float) -> None:
        """Take ownership of an endpoint already validated by protected bootstrap."""
        if type(max_frame_bytes) is not int or not 0 < max_frame_bytes <= MAX_FRAME_BYTES:
            raise ValueError("The broker frame bound must be within the wire limit")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("A positive finite broker timeout is required")
        if (channel.family != socket.AF_UNIX
                or channel.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_SEQPACKET
                or channel.getsockname() or channel.getpeername()):
            raise ValueError("A private connected Unix packet channel is required")
        self._loop = asyncio.get_running_loop()
        channel.setblocking(False)
        self._channel = channel
        self._timeout = timeout
        self._max_frame_bytes = max_frame_bytes
        self._active: asyncio.Task | None = None
        self._closed = False
        self._uncertain_exchange_id: str | None = None

    @property
    def uncertain_exchange_id(self) -> str | None:
        """Dispatch or barrier identity requiring reconciliation."""
        return self._uncertain_exchange_id

    def close(self) -> None:
        self._check_loop()
        self._closed = True
        if self._active is not None and self._active is not asyncio.current_task():
            # Let the active exchange remove its I/O watches before closing.
            self._active.cancel()
        else:
            self._channel.close()

    def _check_loop(self) -> None:
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Broker client used on a different event loop")

    async def seal_targets(self, query: TargetSealQuery) -> TargetSealReply:
        """Bind the metadata response to the exact authorized query and target order."""
        from .protocol import ProtocolError, TargetSealReply, decode, encode, seal_query_digest

        request = encode(query)
        digest = seal_query_digest(query)

        def decode_reply(frame: bytes) -> TargetSealReply:
            reply = decode(frame)
            if (not isinstance(reply, TargetSealReply)
                    or reply.query_id != query.query_id
                    or reply.operation_digest != digest
                    or tuple(target.path for target in reply.targets) != query.paths):
                raise ProtocolError("Broker resource seal does not match the query")
            return reply

        return await self.exchange(request, decode_reply, exchange_id=query.query_id)

    async def read_target(self, query: TargetReadQuery) -> TargetReadReply:
        """Read a bounded slice under the exact outstanding target seal."""
        from .protocol import ProtocolError, TargetReadReply, decode, encode, read_query_digest

        digest = read_query_digest(query)

        def decode_reply(frame: bytes) -> TargetReadReply:
            reply = decode(frame)
            if (not isinstance(reply, TargetReadReply) or reply.query_id != query.query_id
                    or reply.request_digest != digest
                    or (reply.content is not None and (len(reply.content) > query.length
                        or (not reply.eof and len(reply.content) != query.length)))):
                raise ProtocolError("Broker target read does not match the query")
            return reply

        return await self.exchange(encode(query), decode_reply, exchange_id=query.query_id)

    async def query_workspace(self, query):
        """One read-only observation, bound to the exact query."""
        from .protocol import ProtocolError, WorkspaceQueryReply, decode, encode, workspace_query_digest

        digest = workspace_query_digest(query)

        def decode_reply(frame: bytes) -> WorkspaceQueryReply:
            reply = decode(frame)
            if (not isinstance(reply, WorkspaceQueryReply) or reply.query_id != query.query_id
                    or reply.request_digest != digest
                    or (reply.content is not None and len(reply.content) > query.length)
                    or len(reply.entries) > query.length):
                raise ProtocolError("Broker query reply does not match the query")
            return reply

        return await self.exchange(encode(query), decode_reply, exchange_id=query.query_id)

    async def submit_patch(self, admission: PatchAdmission) -> Settlement:
        """Return a transport-bound settlement for security witness validation."""
        return await self._settlement(
            admission, operation_id=admission.operation_id,
            dispatch_id=admission.dispatch_id, operation_digest=admission.digest,
        )

    async def patch_status(self, query: StatusQuery) -> Settlement:
        """Recover by transaction key without retaining the mutation payload."""
        return await self._settlement(
            query, operation_id=query.operation_id,
            dispatch_id=query.dispatch_id, operation_digest=query.operation_digest,
        )

    async def _settlement(
        self, message: PatchAdmission | StatusQuery, *,
        operation_id: str, dispatch_id: str, operation_digest: str,
    ) -> Settlement:
        from .protocol import ProtocolError, Settlement, decode, encode

        def decode_reply(frame: bytes) -> Settlement:
            reply = decode(frame)
            if (not isinstance(reply, Settlement)
                    or reply.transaction_id != operation_id
                    or reply.dispatch_id != dispatch_id
                    or reply.operation_digest != operation_digest):
                raise ProtocolError("Broker settlement does not match the exchange")
            return reply

        return await self.exchange(encode(message), decode_reply, exchange_id=dispatch_id)

    async def acknowledge_revision(self, barrier: RevisionBarrier) -> None:
        """Wait for the acknowledgment of this exact revocation barrier."""
        from .protocol import BarrierAcknowledgment, ProtocolError, decode, encode

        def decode_reply(frame: bytes) -> None:
            reply = decode(frame)
            if reply != BarrierAcknowledgment(barrier.barrier_id, barrier.revision):
                raise ProtocolError("Broker acknowledgment does not match the revision barrier")

        await self.exchange(encode(barrier), decode_reply, exchange_id=barrier.barrier_id)

    async def exchange(
        self,
        request_frame: bytes,
        decode_matching_reply: Callable[[bytes], Reply],
        *,
        exchange_id: str,
    ) -> Reply:
        """Send one canonical request frame and decode only its bound reply.

        The trusted security codec supplies the request and a decoder that
        rejects mismatched bindings. The client never reconnects or replays.
        """
        self._check_loop()
        if self._closed:
            raise BrokerUnavailable("Workspace broker channel is closed")
        if self._active is not None:
            raise BrokerUnavailable("Workspace broker channel has an active exchange")
        if (type(request_frame) is not bytes
                or not 0 < len(request_frame) <= self._max_frame_bytes
                or not isinstance(exchange_id, str)
                or not exchange_id):
            raise ValueError("Invalid broker exchange")
        self._active = asyncio.current_task()
        packet_sent = False
        unsent_size_refusal = False
        try:
            async with asyncio.timeout(self._timeout):
                # Each Unix sequenced-packet write enqueues a complete packet.
                for packet in frame_packets(request_frame):
                    try:
                        await self._loop.sock_sendall(self._channel, packet)
                    except OSError as exc:
                        unsent_size_refusal = not packet_sent and exc.errno == errno.EMSGSIZE
                        raise
                    packet_sent = True
                response = FrameReader(self._max_frame_bytes)
                while True:
                    packet = await self._loop.sock_recv(self._channel, MAX_PACKET_BYTES + 1)
                    if (reply := response.accept(packet)) is not None:
                        return decode_matching_reply(reply)
        except BaseException as exc:
            if unsent_size_refusal:
                raise BrokerUnavailable("Broker packet exceeds channel capacity") from exc
            self._uncertain_exchange_id = exchange_id
            self.close()
            if isinstance(exc, Exception):
                raise BrokerOutcomeUnknown("Workspace broker exchange settlement is unknown") from exc
            raise
        finally:
            self._active = None
