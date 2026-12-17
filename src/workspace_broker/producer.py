"""Exact patch producer for a supervisor-owned channel. Not a tool or activation API."""
from hashlib import sha256
import json
from uuid import uuid4

from .authority import (_apply_hunks, _live_patch_authority, admit_from_gate08, exact_patch_text,
                        parse_patch, patch_preimage_text, protected_patch_path)
from .protocol import (MAX_FRAME_BYTES, MAX_TARGET_READ_BYTES, TargetReadQuery, TargetReference,
                       TargetSealQuery)


async def pin_patch_for_approval(mount, operation, authority):
    """Bind existing targets to the bytes observed when offering the exact card."""
    from src.agent_runtime.authority import ExactOperation
    from .reads import ReadRefused, query_locked, require_workspace_scope

    text = exact_patch_text(operation.input).replace('\r\n', '\n').replace('\r', '\n')
    digests = {}
    budget = MAX_FRAME_BYTES
    try:
        async with mount.lock:
            require_workspace_scope(mount, authority)
            for target in parse_patch(text):
                path = protected_patch_path(target['path'])
                data = bytearray()
                while True:
                    reply = await query_locked(mount, authority, 'read', path, offset=len(data),
                                               length=min(MAX_TARGET_READ_BYTES, budget + 1))
                    if target['kind'] == 'add' and reply.status == 'not_found':
                        break
                    if target['kind'] == 'add' or reply.status != 'ok' or reply.size > budget + len(data):
                        raise ValueError('Protected approval target is unavailable or changed')
                    chunk = reply.content or b''
                    if len(chunk) > budget or (not chunk and not reply.eof):
                        raise ValueError('Protected approval preimages exceed the read limit')
                    data.extend(chunk)
                    budget -= len(chunk)
                    if reply.eof:
                        digest = sha256(data).hexdigest()
                        if target.get('expected_sha256', digest) != digest:
                            raise ValueError('Protected patch preimage changed since it was observed')
                        old_text = patch_preimage_text(data)
                        if target['kind'] == 'update':
                            _apply_hunks(old_text, target['hunks'], path)
                        if 'expected_sha256' not in target:
                            digests[(target['kind'], path)] = digest
                        break
    except ReadRefused as error:
        raise ValueError(str(error)) from error
    lines = []
    for line in text.split('\n'):
        lines.append(line)
        for kind in ('update', 'delete'):
            prefix = f'*** {kind.title()} File: '
            if line.startswith(prefix) and (digest := digests.get((kind, line[len(prefix):].strip()))):
                lines.append(f'*** Expected SHA256: {digest}')
    return ExactOperation.normalize(operation.transport_tool, json.dumps({'patch_text': '\n'.join(lines)}))


async def prepare_patch(client, *, authority, operation, action, invocation, scope, policy_revision,
                        expires_at_ms, approval=None):
    """Seal and read only paths named by the entered dispatch; never open application paths.

    This is not a workspace reader. Only update hunks need old bytes; add and
    delete require only the sealed existence/hash proof. No mutation is sent.
    Revalidate the live bindings and persist recovery before returning to caller.
    """
    bindings = dict(authority=authority, operation=operation, action=action, invocation=invocation,
                    scope=scope, approval=approval, expires_at_ms=expires_at_ms)
    _, operations = _live_patch_authority(**bindings)
    query = TargetSealQuery(uuid4().hex, authority.request_id, str(invocation.journal_invocation_id),
                            action.action_id, str(action.dispatch_id), authority.owner, authority.session_id,
                            authority.project_id, scope.workspace_id, policy_revision, operation.input,
                            tuple(op['path'] for op in operations))
    reply = await client.seal_targets(query)
    targets = []
    budget = MAX_FRAME_BYTES
    for op, sealed in zip(operations, reply.targets, strict=True):
        kind, path = op['kind'], op['path']
        if sealed.path != path or (kind == 'add') == sealed.exists:
            raise ValueError('Patch target does not match the sealed state')
        if op.get('expected_sha256', sealed.sha256) != sealed.sha256:
            raise ValueError('Protected patch preimage changed since it was observed')
        if kind == 'add':
            new_bytes = op['content'].encode('utf-8')
        elif kind == 'delete':
            new_bytes = None
        else:
            data = bytearray()
            while True:
                # Probe at most one byte beyond the aggregate bound to distinguish EOF.
                read = TargetReadQuery(uuid4().hex, reply.seal_id, reply.namespace_generation, reply.operation_digest,
                                       path, len(data), min(MAX_TARGET_READ_BYTES, budget + 1))
                chunk = await client.read_target(read)
                if chunk.content is None or len(chunk.content) > budget or (not chunk.content and not chunk.eof):
                    raise ValueError('Patch preimage exceeds the bounded read contract')
                budget -= len(chunk.content)
                data.extend(chunk.content)
                if chunk.eof:
                    break
            if sha256(data).hexdigest() != sealed.sha256:
                raise ValueError('Patch preimage differs from its seal')
            old = patch_preimage_text(data)
            new_bytes = _apply_hunks(old, op['hunks'], path).encode('utf-8')
        targets.append(TargetReference(path, kind, sealed.sha256, new_bytes))
    return admit_from_gate08(**bindings, targets=tuple(targets), policy_revision=policy_revision,
                             seal_query=query, seal_reply=reply)
