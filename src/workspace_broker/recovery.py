"""Application-side status-only recovery. Records contain no mutation payload.

The caller must use a recovered broker on the *same* persistent backing with
exclusive ownership of its scope and the previous submitter gone. An empty
journal on a replacement volume cannot establish refusal on the old volume.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib

from .protocol import MAX_TARGETS, PatchAdmission, Settlement, StatusQuery, TargetPoststate


@dataclass(frozen=True)
class PendingPatch:
    sequence: int
    effect_id: str
    owner: str
    project: str | None
    workspace: str
    query: StatusQuery
    before: tuple[TargetPoststate, ...]
    after: tuple[TargetPoststate, ...]

    def __post_init__(self):
        if (type(self.sequence) is not int or self.sequence < 1
                or any(not isinstance(s, str) or not s for s in (self.effect_id, self.owner, self.workspace))
                or (self.project is not None and not isinstance(self.project, str))
                or not isinstance(self.query, StatusQuery)
                or not 1 <= len(self.before) <= MAX_TARGETS or len(self.after) != len(self.before)
                or any(b.path != a.path or not (b.exists or a.exists) for b, a in zip(self.before, self.after))
                or len({b.path for b in self.before}) != len(self.before)):
            raise ValueError('Malformed pending patch')

    @classmethod
    def from_admission(cls, sequence: int, effect_id: str, admission: PatchAdmission):
        before = tuple(TargetPoststate(t.path, t.expected_sha256 is not None, t.expected_sha256)
                       for t in admission.targets)
        after = tuple(TargetPoststate(t.path, t.new_bytes is not None,
                                      hashlib.sha256(t.new_bytes).hexdigest() if t.new_bytes is not None else None)
                      for t in admission.targets)
        return cls(sequence, effect_id, admission.owner, admission.project, admission.workspace,
                   StatusQuery(admission.operation_id, admission.digest, admission.dispatch_id,
                               admission.namespace_generation), before, after)

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise ValueError('Malformed pending patch')
        return cls(**{**value, 'query': StatusQuery(**value['query']),
                      **{k: tuple(TargetPoststate(**t) for t in value[k]) for k in ('before', 'after')}})

    def accepts(self, settlement: Settlement) -> bool:
        q = self.query
        return (isinstance(settlement, Settlement)
                and (settlement.transaction_id, settlement.operation_digest, settlement.dispatch_id) ==
                    (q.operation_id, q.operation_digest, q.dispatch_id)
                and settlement.witness == {'verified_commit': self.after,
                                           'verified_rollback': self.before}.get(settlement.kind, ()))


async def reconcile_patches(log, client, scope):
    """Reconcile a reopened effect log via the supervisor-selected workspace channel.

    Only call during exclusive startup, before normal service. Never resubmit.
    Transport/validation/persistence errors abort recovery, retaining the key.
    Records for other workspaces must be reconciled on their own channels.
    """
    from src.agent_runtime.effects import BrokerEffectSettlement

    for pending in log.pending_patches():
        if (pending.owner, pending.project, pending.workspace) != (scope.owner, scope.project_id, scope.workspace_id):
            continue
        reply = await client.patch_status(pending.query)
        if not pending.accepts(reply):
            raise ValueError('Broker status does not match pending admission')
        proof = BrokerEffectSettlement(reply.kind, reply.transaction_id, reply.dispatch_id, reply.operation_digest,
                                       reply.mutation_attempted, tuple((t.path, t.exists, t.sha256) for t in reply.witness))
        log.broker_outcome(pending.effect_id, proof)


async def reconcile_store(directory, mounts):
    """Exclusive startup barrier for an existing protected effect store.

    ``mounts`` comes from the supervisor, never from a run, a path in a log
    or an HTTP request. A missing scope blocks startup. No scans of application
    workspaces, replay of claims, mutation submissions or generic recovery.
    Caller must exclude live submitters for the entire scan and reconciliation.
    """
    import os
    from pathlib import Path
    import re
    import stat
    from src.agent_runtime.effect_log import EffectLog, EffectPersistenceError

    directory = Path(directory)
    info = directory.lstat()  # missing store is not an empty store
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise EffectPersistenceError('Protected effect store is not private')
    channels = {}
    for scope, client in mounts:
        key = (scope.owner, scope.project_id, scope.workspace_id)
        if key in channels:
            raise ValueError('Ambiguous recovery channel')
        channels[key] = (scope, client)

    count = 0
    for path in sorted(directory.iterdir()):
        if path.suffix != '.jsonl':
            continue
        info = path.lstat()
        if (not re.fullmatch('[a-f0-9]{32}', path.stem) or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1):
            raise EffectPersistenceError('Invalid protected effect log')
        log = EffectLog.load(path.stem, directory=directory)
        pending = log.pending_patches()
        for key in dict.fromkeys((p.owner, p.project, p.workspace) for p in pending):
            if key not in channels:
                raise EffectPersistenceError('No supervised channel for pending patch')
            scope, client = channels[key]
            await reconcile_patches(log, client, scope)
        count += len(pending)
    return count
