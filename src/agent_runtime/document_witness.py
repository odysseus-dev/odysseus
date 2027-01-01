"""Historical evidence written in the native document creation transaction."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from .durability.contracts import EvidenceError, digest
from .effects import Coverage, ObservationMechanism, Postcondition, Predicate, resource_ref
from .journal import dispatch_identity
from .resources import OwnedResource


DOCUMENT_CREATION = "native-document-creation:v1"


@dataclass(frozen=True)
class DocumentCreationWitness:
    journal_invocation_id: str
    action_id: str
    dispatch_id: str
    grant_seq: int
    operation_digest: str
    binding_digest: str
    owner: str
    session_id: str
    source_id: str
    input_digest: str
    document_id: str
    version_id: str
    content_digest: str

    @property
    def reference(self) -> str:
        return DOCUMENT_CREATION + ":" + digest(asdict(self))

    @property
    def target(self):
        return resource_ref(OwnedResource("documents", self.owner, self.session_id, "documents",
                                         self.document_id, self.version_id, self.session_id), "record")

    def insert(self, connection) -> None:
        values = asdict(self)
        connection.execute(
            f"INSERT INTO main.b2_document_creations ({','.join(values)}) "
            f"VALUES ({','.join('?' for _ in values)})", tuple(values.values()),
        )


def read_document_witness(connection, journal_id, action_id) -> DocumentCreationWitness | None:
    """Read a committed witness scoped to its immutable journal association."""
    row = connection.execute("""SELECT w.* FROM main.b2_document_creations w
        JOIN main.b2_operations o USING (journal_invocation_id, action_id)
        JOIN main.b2_journals j USING (journal_invocation_id)
        JOIN main.b2_executions e USING (logical_execution_id)
        JOIN main.b2_events grant ON grant.logical_execution_id=j.logical_execution_id
          AND grant.attempt_id=j.attempt_id AND grant.generation=j.generation AND grant.seq=w.grant_seq
          AND grant.kind='dispatch_granted' AND grant.event_key='grant:' || w.action_id
        WHERE w.journal_invocation_id=? AND w.action_id=? AND w.grant_seq=o.grant_seq
          AND w.operation_digest=o.operation_digest AND w.binding_digest=o.binding_digest
          AND w.owner=e.owner AND w.session_id=e.session_id""", (journal_id, action_id)).fetchone()
    if row is None:
        return None
    witness = DocumentCreationWitness(*row)
    if witness.dispatch_id != dispatch_identity(action_id):
        raise EvidenceError("Native document witness has an inconsistent dispatch identity")
    return witness


def require_document_witness(connection, view, claim, references, resource_keys) -> DocumentCreationWitness:
    """Cross-check canonical effect lineage against the resource owner's commit."""
    witness = read_document_witness(connection, claim.run_id, claim.action_id)
    if witness is None:
        raise EvidenceError("Committed native document witness unavailable")
    target = witness.target
    if (tuple(resource_keys) != (DOCUMENT_CREATION, target.location_key)
            or claim.impact_scope != (target,)
            or claim.obligations != (Postcondition(target, Predicate.CONTENT_SHA256, witness.content_digest),)
            or claim.operation.input_sha256 != witness.input_digest
            or digest(claim.operation.to_dict()) != witness.operation_digest):
        raise EvidenceError("Native document witness differs from the granted claim")
    observations = [record for record in view.history.observations
                    if any(ref.record_kind == "observation" and ref.sequence == record.sequence
                           for ref in references)]
    if len(observations) != 1:
        raise EvidenceError("Exact native document observation required")
    observed = observations[0]
    if (observed.resource != target or observed.mechanism is not ObservationMechanism.NATIVE_DOCUMENT_COMMIT
            or observed.coverage is not Coverage.COMPLETE or observed.exists is not True
            or observed.content_sha256 != witness.content_digest or observed.evidence_event_id != witness.reference
            or (observed.source_action_id, observed.source_execution_id) != (witness.action_id, witness.dispatch_id)):
        raise EvidenceError("Canonical observation differs from the native document witness")
    return witness
