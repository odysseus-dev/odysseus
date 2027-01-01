"""Private connected-channel admission for broker-owned workspace mutation.

This process has no listener. A trusted bootstrap must provision the endpoint,
separate credential, protected backing and process-inspection boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import socket
import time
from uuid import uuid4

from .authority import exact_patch_text, parse_patch, validate_patch_targets
from .framing import FrameReader, MAX_PACKET_BYTES, frame_packets
from .protocol import (
    BarrierAcknowledgment, MAX_FRAME_BYTES, PatchAdmission, ProtocolError,
    RevisionBarrier, SealedTarget, Settlement, StatusQuery, TargetPoststate,
    TargetReadQuery, TargetReadReply, TargetSealQuery, TargetSealReply, WorkspaceQuery, decode, encode,
    read_query_digest, seal_query_digest,
)
from .queries import answer as answer_query
from .transactions import RecoveryRequired, TransactionError, WorkspaceTransactions, _persist


class BrokerBoundaryError(RuntimeError):
    pass


@dataclass(frozen=True)
class BrokerScope:
    owner: str
    project: str | None
    workspace: str
    policy_revision: str


@dataclass(frozen=True)
class _IssuedSeal:
    query: TargetSealQuery
    reply: TargetSealReply
    identities: tuple[tuple[int, int, str] | None, ...]


def _private_directory(path: Path, uid: int) -> None:
    info = path.lstat()
    if not path.is_dir() or path.is_symlink() or info.st_uid != uid or info.st_mode & 0o077:
        raise BrokerBoundaryError("Broker storage is not private to the broker credential")


def receive_frame(connection: socket.socket) -> bytes:
    reader = FrameReader(MAX_FRAME_BYTES)
    while True:
        packet = connection.recv(MAX_PACKET_BYTES + 1)
        if (frame := reader.accept(packet)) is not None:
            return frame


def send_frame(connection: socket.socket, message) -> None:
    for packet in frame_packets(encode(message)):
        if connection.send(packet) != len(packet):
            raise OSError("Incomplete broker packet")


class BrokerServer:
    """One serialized protected workspace on a supervisor-delivered endpoint."""

    def __init__(self, *, connection: socket.socket, transactions: WorkspaceTransactions,
                 scope: BrokerScope, expected_broker_uid: int,
                 expected_application_uid: int):
        if (not isinstance(connection, socket.socket) or connection.family != socket.AF_UNIX
                or connection.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_SEQPACKET):
            raise BrokerBoundaryError("Broker requires a connected Unix packet endpoint")
        if connection.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            raise BrokerBoundaryError("Broker cannot use a listening endpoint")
        try:
            connection.getpeername()
        except OSError as error:
            raise BrokerBoundaryError("Broker endpoint has no connected peer") from error
        if expected_broker_uid == expected_application_uid or os.geteuid() != expected_broker_uid:
            raise BrokerBoundaryError("Broker credential differs from provisioned identity")
        for directory in (transactions.workspace, transactions.state, transactions.journal,
                          transactions.stage, transactions.backup):
            _private_directory(directory, expected_broker_uid)
        if not scope.owner or not scope.workspace or not scope.policy_revision:
            raise BrokerBoundaryError("Incomplete broker scope")
        self.connection = connection
        self.transactions = transactions
        self.scope = scope
        self._revision_path = transactions.state / "revision.json"
        transient = self._revision_path.with_name(self._revision_path.name + ".writing")
        if transient.exists():
            transient.unlink()
        if self._revision_path.exists():
            stored = json.loads(self._revision_path.read_text())
            if stored != {"revision": scope.policy_revision}:
                raise BrokerBoundaryError("Policy revision differs from durable broker barrier")
        else:
            _persist(self._revision_path, {"revision": scope.policy_revision})
        self.policy_revision = scope.policy_revision
        self._generation_path = transactions.state / "generation.json"
        transient = self._generation_path.with_name(self._generation_path.name + ".writing")
        if transient.exists():
            transient.unlink()
        if self._generation_path.exists():
            stored = json.loads(self._generation_path.read_text())
            generation = stored.get("generation") if isinstance(stored, dict) else None
            if (not isinstance(generation, str) or len(generation) != 32
                    or any(c not in "0123456789abcdef" for c in generation)):
                raise BrokerBoundaryError("Broker namespace generation is invalid")
            self.namespace_generation = generation
        else:
            self.namespace_generation = uuid4().hex
            _persist(self._generation_path, {"generation": self.namespace_generation})
        self._seals: dict[str, _IssuedSeal] = {}

    def _rotate_generation(self) -> None:
        generation = uuid4().hex
        _persist(self._generation_path, {"generation": generation})
        self.namespace_generation = generation
        self._seals.clear()

    def _seal_targets(self, query: TargetSealQuery) -> TargetSealReply:
        if self.transactions._blocked:
            raise RecoveryRequired("Unresolved broker transaction blocks resource sealing")
        if ((query.owner, query.project, query.workspace, query.policy_revision) !=
                (self.scope.owner, self.scope.project, self.scope.workspace, self.policy_revision)):
            raise ProtocolError("Target seal scope differs from broker scope")
        operations = parse_patch(exact_patch_text(query.normalized_input))
        if tuple(operation["path"] for operation in operations) != query.paths:
            raise ProtocolError("Target seal paths differ from patch")
        targets = []
        identities = []
        for operation in operations:
            path = operation["path"]
            missing = self.transactions._missing_parents(path)
            if missing:
                identity = None
            else:
                fd, leaf, _ = self.transactions._parent(path)
                try:
                    identity = self.transactions._identity(fd, leaf)
                finally:
                    os.close(fd)
            if (operation["kind"] == "add") != (identity is None):
                raise ProtocolError("Patch target state differs from requested role")
            identities.append(identity)
            targets.append(SealedTarget(path, identity is not None, identity[2] if identity else None))
        reply = TargetSealReply(query.query_id, uuid4().hex, self.namespace_generation,
                                seal_query_digest(query), tuple(targets))
        if len(self._seals) >= 1024:
            self._seals.pop(next(iter(self._seals)))
        self._seals[reply.seal_id] = _IssuedSeal(query, reply, tuple(identities))
        return reply

    def _read_target(self, request: TargetReadQuery) -> TargetReadReply:
        digest = read_query_digest(request)
        refused = TargetReadReply(request.query_id, digest, None, False)
        issued = self._seals.get(request.seal_id)
        if (issued is None or self.transactions._blocked
                or request.namespace_generation != self.namespace_generation
                or request.seal_operation_digest != issued.reply.operation_digest
                or issued.query.policy_revision != self.policy_revision
                or request.path not in issued.query.paths):
            return refused
        identity = issued.identities[issued.query.paths.index(request.path)]
        if identity is None:
            return refused
        try:
            data, eof = self.transactions.read_sealed(request.path, identity, request.offset, request.length)
        except (OSError, TransactionError):
            return refused
        return TargetReadReply(request.query_id, digest, data, eof)

    def _verify_seal(self, admission: PatchAdmission) -> bool:
        issued = self._seals.get(admission.seal_id)
        if issued is None or admission.namespace_generation != self.namespace_generation:
            return False
        query, reply = issued.query, issued.reply
        if (admission.namespace_generation != reply.namespace_generation
                or (admission.request_id, admission.invocation_id, admission.action_id,
                    admission.dispatch_id, admission.owner, admission.session, admission.project,
                    admission.workspace, admission.policy_revision, admission.patch_text) !=
                   (query.request_id, query.invocation_id, query.action_id, query.dispatch_id,
                    query.owner, query.session, query.project, query.workspace,
                    query.policy_revision, query.normalized_input)
                or len(admission.targets) != len(reply.targets)):
            return False
        for target, sealed, identity in zip(admission.targets, reply.targets, issued.identities):
            if (target.path != sealed.path or target.expected_sha256 != sealed.sha256
                    or (target.role == "add") != (not sealed.exists)):
                return False
            if identity is not None:
                fd, leaf, _ = self.transactions._parent(target.path)
                try:
                    if self.transactions._identity(fd, leaf) != identity:
                        return False
                finally:
                    os.close(fd)
        return True

    def _settlement(self, record: dict, dispatch_id: str) -> Settlement:
        phase = record["phase"]
        if phase in {"prepared", "reserved"}:
            phase = "refused_before_entry"
        elif phase == "entered":
            phase = "uncertain_partial"
        if phase == "verified_commit":
            witness = tuple(TargetPoststate(item["path"], item["sha256"] is not None, item["sha256"])
                            for item in record["post_state"])
        elif phase == "verified_rollback":
            witness = tuple(TargetPoststate(item["path"], item["prior"] is not None,
                                            item["prior"][2] if item["prior"] else None)
                            for item in record["entries"])
        else:
            witness = ()
        return Settlement(phase, record["operation_id"], record["operation_digest"],
                          record.get("dispatch_id") or dispatch_id, bool(record["mutation_attempted"]), witness)

    def dispatch(self, message):
        # Parsing, backing-state derivation, admission and commit share one
        # serialization point, including policy barriers and status reads.
        with self.transactions._mutex:
            return self._dispatch_locked(message)

    def _dispatch_locked(self, message):
        if isinstance(message, RevisionBarrier):
            # The application must acknowledge this before declaring the
            # corresponding revocation effective. Commit and barrier share
            # this serialized channel and workspace transaction order.
            _persist(self._revision_path, {"revision": message.revision})
            self.policy_revision = message.revision
            self._seals.clear()
            return BarrierAcknowledgment(message.barrier_id, message.revision)
        if isinstance(message, TargetSealQuery):
            return self._seal_targets(message)
        if isinstance(message, TargetReadQuery):
            return self._read_target(message)
        if isinstance(message, WorkspaceQuery):
            return answer_query(message, workspace=self.transactions.workspace, scope=self.scope,
                                policy_revision=self.policy_revision,
                                blocked=self.transactions._blocked)
        if isinstance(message, StatusQuery):
            record = self.transactions.status(message.operation_id, message.operation_digest,
                                              message.dispatch_id)
            if record is None:
                # Absence on a replacement volume, or while the original seal
                # could still enter, is not proof of no effect. Every mutation
                # rotates the durable generation before entering. Legacy keys
                # can recover a present record but cannot prove absence.
                if (message.absent_generation != self.namespace_generation
                        or self._seals or self.transactions._blocked):
                    raise ProtocolError("Cannot establish non-entry on this broker generation")
                return Settlement("refused_before_entry", message.operation_id,
                                  message.operation_digest, message.dispatch_id, False, ())
            return self._settlement(record, message.dispatch_id)
        if not isinstance(message, PatchAdmission):
            raise ProtocolError("Broker received an unsupported client message")
        try:
            prior = self.transactions.status(message.operation_id, message.digest, message.dispatch_id)
            if prior is not None:
                return self._settlement(prior, message.dispatch_id)
            if (message.owner != self.scope.owner or message.project != self.scope.project
                    or message.workspace != self.scope.workspace
                    or message.policy_revision != self.policy_revision
                    or message.expires_at_ms <= int(time.time() * 1000)
                    or not self._verify_seal(message)):
                return self._settlement(self.transactions.refuse(message.operation_id, message.digest,
                                                                  message.dispatch_id), message.dispatch_id)
            mutations = validate_patch_targets(message, self.transactions)
            self._rotate_generation()
            record = self.transactions.execute(message.operation_id, message.digest,
                                               mutations, dispatch_id=message.dispatch_id)
            return self._settlement(record, message.dispatch_id)
        except (ValueError, TransactionError, RecoveryRequired, UnicodeError, OSError):
            # Entry, if any, is represented by the journal. Never infer no
            # effect from an exception after the transaction could start.
            try:
                record = self.transactions.status(message.operation_id, message.digest,
                                                  message.dispatch_id)
            except TransactionError:
                record = None
            if record is not None:
                return self._settlement(record, message.dispatch_id)
            return self._settlement(self.transactions.refuse(message.operation_id, message.digest,
                                                              message.dispatch_id), message.dispatch_id)

    def serve_once(self):
        try:
            message = decode(receive_frame(self.connection))
            response = self.dispatch(message)
            send_frame(self.connection, response)
            return response
        except (OSError, EOFError, ProtocolError):
            self.connection.close()
            raise

    def serve_forever(self) -> None:
        try:
            while True:
                try:
                    self.serve_once()
                except EOFError:
                    return
        finally:
            self.connection.close()
            self.transactions.close()
