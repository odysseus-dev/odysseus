"""Read-only source references for projection owners, without history migration."""
from __future__ import annotations

from base64 import b64decode
from collections import Counter, defaultdict, deque
from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
import re
import sqlite3

from ..authority import RequestAuthority
from ..project_authority import Conflict as ProjectConflict, session_project_id, verify_project_membership
from .contracts import Conflict, text
from .history_identity import has_table, session_incarnation
from .store import principal

_INCARNATION = re.compile(r"[0-9a-f]{32}")
_BLOCK_TYPES = frozenset({
    "text", "image", "image_url", "audio", "input_audio", "input_image", "document", "file",
})
_OMITTED_MEDIA = re.compile(
    r"\[(?:inline media omitted from persisted history|[0-9]+ inline media payloads? omitted)\]"
)
_MIME_TYPE = re.compile(r"[ \t]*([a-zA-Z0-9][a-zA-Z0-9.+_-]*/[a-zA-Z0-9][a-zA-Z0-9.+_-]*)[ \t]*")
# RFC 2045 tokens and quoted values in a single stored declaration.
_MIME_TOKEN = r"[a-zA-Z0-9!#$%&'*+.^_`{|}~-]+"
_MIME_QUOTED = r'"(?:[\t\x20-\x21\x23-\x5b\x5d-\x7e]|\\[\t\x20-\x7e])*"'
_MIME_PARAMETER = re.compile(rf";[ \t]*({_MIME_TOKEN})[ \t]*=[ \t]*(?:{_MIME_TOKEN}|{_MIME_QUOTED})[ \t]*")


@dataclass(frozen=True)
class SourceReferenceV1:
    owner: str
    session_id: str
    message_id: str
    # Legacy history has no durable revision counter. None is explicit, not a
    # manufactured revision 1. Digest comparison supplies optimistic validity.
    revision: int | None
    content_digest: str
    provenance: str = "existing_persisted_row"
    format_version: int = 1
    session_incarnation: str | None = None
    message_incarnation: str | None = None


@dataclass(frozen=True)
class ResolvedSourceV1:
    reference: SourceReferenceV1
    role: str
    body: str


def _metadata_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Ambiguous stored message metadata")
    return result


def _json_digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _source_reference(owner, session, message_id, role, body, metadata, session_token, message_token):
    # History can exceed control-event limits. Hash it without logging it.
    digest = _json_digest({"version": 1, "owner": owner, "session_id": session,
                           "message_id": message_id, "revision": None, "role": role,
                           "content": body, "metadata": metadata})
    return SourceReferenceV1(owner, session, message_id, None, digest,
                             session_incarnation=session_token, message_incarnation=message_token)


def resolve_source(connection, authority, message_id, *, expected: SourceReferenceV1 | None = None) -> ResolvedSourceV1:
    """Read authenticated stored body and provenance in one SQLite statement.

    Use the actual ingress authority. To resolve a previously issued
    reference, require equality with that reference before releasing the body.
    The body is the exact stored text, including serialized multimodal data.
    """
    owner, session, _ = principal(authority)
    text(message_id, "persisted message identity")
    tracked = has_table(connection, "b2_session_incarnations")
    if tracked:
        identity_fields = ", i.incarnation, mi.incarnation"
        identity_joins = """JOIN main.b2_session_incarnations i ON i.session_id=s.id
            JOIN main.b2_message_incarnations mi ON mi.message_id=m.id"""
    else:
        identity_fields, identity_joins = ",NULL,NULL", ""
    row = connection.execute(f"""SELECT m.id,m.role,m.content,m.metadata{identity_fields}
        FROM main.chat_messages m JOIN main.sessions s ON s.id=m.session_id {identity_joins}
        WHERE m.id=? AND m.session_id=? AND s.owner=?""", (message_id, session, owner)).fetchone()
    if row is None:
        raise Conflict("Source unavailable or owner/session mismatch")
    try:
        if not isinstance(row[1], str) or not isinstance(row[2], str):
            raise ValueError("Invalid stored message")
        metadata = json.loads(row[3], object_pairs_hook=_metadata_object) if row[3] is not None else None
        bound_project = session_project_id(connection, session)
        msg_project = metadata.get("project_id") if isinstance(metadata, dict) else None
        if msg_project and bound_project and msg_project != bound_project:
            raise Conflict("Message project metadata conflicts with authoritative session project binding")
        effective_project = bound_project or msg_project
        if effective_project:
            auth_project = getattr(authority, "project_id", None)
            if not auth_project or auth_project != effective_project:
                raise Conflict("Persisted project source has no authoritative membership binding")
            try:
                verify_project_membership(connection, owner, effective_project, session)
            except ProjectConflict as error:
                raise Conflict(str(error)) from error
        reference = _source_reference(owner, session, row[0], row[1], row[2], metadata, row[4], row[5])
    except (ValueError, TypeError, RecursionError) as error:
        raise Conflict("Legacy source metadata unavailable for strict projection") from error
    if expected is not None and (type(expected) is not SourceReferenceV1 or expected != reference):
        raise Conflict("Persisted source reference changed")
    return ResolvedSourceV1(reference, row[1], row[2])


def read_source_reference(connection, authority, message_id) -> SourceReferenceV1:
    return resolve_source(connection, authority, message_id).reference


def _valid_incarnation(token):
    return isinstance(token, str) and _INCARNATION.fullmatch(token) is not None


def _snapshot_project(connection, authority, owner, session):
    project = None
    if has_table(connection, "session_projects"):
        row = connection.execute("SELECT project_id FROM main.session_projects WHERE session_id=?",
                                 (session,)).fetchone()
        if row is not None:
            project = row[0]
            if not isinstance(project, str) or not project:
                raise Conflict("Session project binding unavailable")
    if authority.project_id != project:
        raise Conflict("Session project binding differs from ingress authority")
    if project is None:
        return None, None
    # The existing membership helper uses unqualified names. Its evidence
    # must be from the same main database as the session and its history.
    if (not all(has_table(connection, name) for name in ("projects", "project_members"))
            or connection.execute("""SELECT 1 FROM temp.sqlite_master
                WHERE name COLLATE NOCASE IN ('projects','project_members','session_projects')""").fetchone()):
        raise Conflict("Authoritative project membership unavailable")
    try:
        binding = verify_project_membership(connection, owner, project, session)
    except ProjectConflict as error:
        raise Conflict("Authoritative project membership unavailable") from error
    if type(binding.revision) is not int or binding.revision <= 0:
        raise Conflict("Authoritative project revision unavailable")
    return project, binding.revision


def _message_content(body):
    # The legacy recognizer leaves JSON-looking text alone unless every
    # block has a recognized type. Decode recognized arrays again strictly.
    if body.startswith('[{') and '"type"' in body:
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            return body
        if isinstance(parsed, list) and parsed and all(
            isinstance(block, dict) and isinstance(block.get("type"), str)
            and block["type"] in _BLOCK_TYPES for block in parsed
        ):
            return json.loads(body, object_pairs_hook=_metadata_object)
    return body


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def _extract_block_id(block, nested=None):
    has_att = "attachment_id" in block
    has_id = "id" in block
    if has_att and has_id and block["attachment_id"] != block["id"]:
        return False, None
    b_id = block.get("attachment_id") if has_att else block.get("id")
    if b_id is not None and (not isinstance(b_id, str) or not b_id.strip()):
        return False, None

    n_id = None
    if isinstance(nested, dict):
        has_n_att = "attachment_id" in nested
        has_n_id = "id" in nested
        if has_n_att and has_n_id and nested["attachment_id"] != nested["id"]:
            return False, None
        n_id = nested.get("attachment_id") if has_n_att else nested.get("id")
        if n_id is not None and (not isinstance(n_id, str) or not n_id.strip()):
            return False, None

    if b_id is not None and n_id is not None and b_id.strip() != n_id.strip():
        return False, None

    final_id = b_id if b_id is not None else n_id
    return True, final_id.strip() if final_id is not None else None


def _inline_media_descriptor(block):
    if not isinstance(block, dict):
        return None
    kind = block.get("type")
    if kind == "image":
        source = block.get("source")
        if not isinstance(source, dict) or source.get("type") != "base64":
            return None
        valid_id, att_id = _extract_block_id(block, source)
        if not valid_id:
            return None
        media_kind, media_type, data = "image", source.get("media_type"), source.get("data")
    elif kind in ("image_url", "audio"):
        payload = block.get(kind)
        url = payload.get("url") if isinstance(payload, dict) else None
        if not isinstance(url, str):
            return None
        header, separator, data = url.partition(",")
        if not separator or not (header.startswith("data:") and header.endswith(";base64")):
            return None
        valid_id, att_id = _extract_block_id(block, payload)
        if not valid_id:
            return None
        media_kind = "image" if kind == "image_url" else "audio"
        media_type = header[len("data:"):-len(";base64")]
    else:
        return None
    if (not isinstance(media_type, str)
            or re.fullmatch(rf"{media_kind}/[a-z0-9][a-z0-9.+_-]*", media_type, re.IGNORECASE) is None
            or not isinstance(data, str)):
        return None
    try:
        raw = b64decode(data, validate=True)
    except ValueError:
        return None
    if not raw:
        return None
    return {
        "media_type": media_type.lower(),
        "digest": hashlib.sha256(raw).hexdigest(),
        "size": len(raw),
        "attachment_id": att_id,
    }


def _has_inline_media(block):
    return _inline_media_descriptor(block) is not None


def _attachment_media_type(value):
    media_type = _MIME_TYPE.match(value) if isinstance(value, str) else None
    if media_type is None:
        return None
    names = set()
    end = media_type.end()
    while end < len(value):
        parameter = _MIME_PARAMETER.match(value, end)
        if parameter is None:
            return None
        name = parameter[1].lower()
        # Encoded and continued attributes require RFC 2231 interpretation.
        if name in names or "*" in name:
            return None
        names.add(name)
        end = parameter.end()
    return media_type[1].lower()


def _validate_attachment_entry(att, seen_att_ids):
    if not isinstance(att, dict):
        raise Conflict("Stored message requires unavailable or unsupported source content")

    has_att = "attachment_id" in att
    has_id = "id" in att
    if has_att and has_id and att["attachment_id"] != att["id"]:
        raise Conflict("Stored message requires unavailable or unsupported source content")
    raw_id = att.get("attachment_id") if has_att else att.get("id")
    if raw_id is not None:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise Conflict("Stored message requires unavailable or unsupported source content")
        att_id = raw_id.strip()
        if att_id in seen_att_ids:
            raise Conflict("Stored message requires unavailable or unsupported source content")
        seen_att_ids.add(att_id)
    else:
        att_id = None

    checksum_keys = [k for k in ("checksum_sha256", "sha256", "hash") if k in att]
    if not checksum_keys:
        raise Conflict("Stored message requires unavailable or unsupported source content")
    for k in checksum_keys:
        if not isinstance(att[k], str):
            raise Conflict("Stored message requires unavailable or unsupported source content")
    normalized_checksums = {att[k].strip().lower() for k in checksum_keys}
    if len(normalized_checksums) != 1:
        raise Conflict("Stored message requires unavailable or unsupported source content")
    att_checksum = next(iter(normalized_checksums))
    if not re.fullmatch(r"[0-9a-f]{64}", att_checksum):
        raise Conflict("Stored message requires unavailable or unsupported source content")

    if "size" in att:
        val = att["size"]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise Conflict("Stored message requires unavailable or unsupported source content")
        att_size = val
    else:
        att_size = None

    if "mime" in att:
        att_mime = _attachment_media_type(att["mime"])
        if att_mime is None:
            raise Conflict("Stored message requires unavailable or unsupported source content")
    else:
        att_mime = None

    for field in ("name", "original_name", "created_at", "uploaded_at", "type"):
        if field in att and not isinstance(att[field], str):
            raise Conflict("Stored message requires unavailable or unsupported source content")

    return {
        "id": att_id,
        "checksum": att_checksum,
        "size": att_size,
        "mime": att_mime,
    }


def _match_attachment_groups(demands, supplies):
    """Fill reference group capacities for one digest by sparse integral flow."""
    source, sink = 0, 1
    demand_nodes = {key: node for node, key in enumerate(demands, start=2)}
    supply_start = 2 + len(demands)
    residual = [{} for _ in range(supply_start + len(supplies))]
    missing = sum(demands.values())
    for key, node in demand_nodes.items():
        residual[node][sink] = demands[key]
        residual[sink][node] = 0

    for supply, ((anonymous, mime, size, own), count) in enumerate(supplies.items(), start=supply_start):
        residual[source][supply] = count
        residual[supply][source] = 0
        compatible = [(labelled, media, length)
                      for labelled in ((False, True) if anonymous else (False,))
                      for media in (mime, None) for length in (size, None)]
        if own is not None:
            compatible.append(own)
        for key in compatible:
            demand = demand_nodes.get(key)
            if demand is None:
                continue
            # Fill direct matches in bulk. Reverse capacities allow later
            # augmentations to undo these choices when groups compete.
            matched = min(residual[source][supply], residual[demand][sink])
            residual[source][supply] -= matched
            residual[supply][source] += matched
            residual[supply][demand] = count - matched
            residual[demand][supply] = matched
            residual[demand][sink] -= matched
            residual[sink][demand] += matched
            missing -= matched
        if not missing:
            return True

    while missing:
        parents = {source: None}
        queue = deque([source])
        while queue and sink not in parents:
            node = queue.popleft()
            for other, capacity in residual[node].items():
                if capacity and other not in parents:
                    parents[other] = node
                    queue.append(other)
        if sink not in parents:
            return False

        path = []
        node = sink
        while node != source:
            parent = parents[node]
            path.append((parent, node))
            node = parent
        matched = min(residual[parent][child] for parent, child in path)
        for parent, child in path:
            residual[parent][child] -= matched
            residual[child][parent] += matched
        missing -= matched
    return True


def _attachments_complete(attachments, descriptors):
    demands = defaultdict(Counter)
    named_refs = {}
    for att in attachments:
        digest, label = att["checksum"], att["id"]
        key = (label is not None, att["mime"], att["size"])
        demands[digest][key] += 1
        if label is not None:
            named_refs[label] = (digest, key)

    supplies = defaultdict(Counter)
    for desc in descriptors:
        digest, label = desc["digest"], desc["attachment_id"]
        if digest not in demands:
            continue
        mime, size = desc["media_type"], desc["size"]
        own = None
        if label in named_refs:
            ref_digest, ref_key = named_refs[label]
            _, ref_mime, ref_size = ref_key
            if ref_digest == digest and ref_mime in (None, mime) and ref_size in (None, size):
                own = ref_key
        # Exact-label options in one group belong to distinct references,
        # since both sides have unique labels. Anonymous copies can fill
        # any remaining slots in those same reference groups.
        supplies[digest][(label is None, mime, size, own)] += 1

    return all(_match_attachment_groups(groups, supplies[digest]) for digest, groups in demands.items())


def _native_message(role, body, fields):
    content = _message_content(body)
    media = [block for block in content if block["type"] != "text"] if isinstance(content, list) else []
    # Recognizing a legacy block type does not establish that it carries
    # provider input. Qualify every media block before selecting any row.
    descriptors = [_inline_media_descriptor(b) for b in media]
    if (fields.get("redacted") is True or fields.get("tool_events")
            or _OMITTED_MEDIA.search(body)
            or any(d is None for d in descriptors)):
        raise Conflict("Stored message requires unavailable or unsupported source content")

    seen_inline_ids = set()
    for d in descriptors:
        if d["attachment_id"] is not None:
            if d["attachment_id"] in seen_inline_ids:
                raise Conflict("Stored message requires unavailable or unsupported source content")
            seen_inline_ids.add(d["attachment_id"])

    if "attachments" in fields:
        raw_attachments = fields["attachments"]
        if not isinstance(raw_attachments, list):
            raise Conflict("Stored message requires unavailable or unsupported source content")
        if raw_attachments:
            if len(raw_attachments) > len(descriptors):
                raise Conflict("Stored message requires unavailable or unsupported source content")
            seen_att_ids = set()
            validated_attachments = [
                _validate_attachment_entry(att, seen_att_ids) for att in raw_attachments
            ]
            if not _attachments_complete(validated_attachments, descriptors):
                raise Conflict("Stored message requires unavailable or unsupported source content")
    message = {"role": role, "content": content}
    for name in ("name", "reasoning_content"):
        if name in fields and not isinstance(fields[name], str):
            raise Conflict("Invalid stored native message field")
    if "tool_call_id" in fields and (role != "tool" or not _nonblank(fields["tool_call_id"])):
        raise Conflict("Invalid stored tool result identity")
    if "tool_calls" in fields:
        calls = fields["tool_calls"]
        if role != "assistant" or not isinstance(calls, list) or not calls:
            raise Conflict("Invalid stored tool call carrier")
        ids = set()
        for call in calls:
            function = call.get("function") if isinstance(call, dict) else None
            if (not isinstance(function, dict) or not _nonblank(function.get("name"))
                    or not isinstance(function.get("arguments"), str)
                    or call.get("type", "function") != "function" or not _nonblank(call.get("id"))
                    or call["id"] in ids):
                raise Conflict("Invalid or ambiguous stored tool call")
            ids.add(call["id"])
    for name in ("tool_calls", "tool_call_id", "name", "reasoning_content"):
        if name in fields:
            message[name] = deepcopy(fields[name])
    return message


def _is_direct_request(message, fields):
    if (message["role"] != "user" or fields.get("source") == "slash"
            or fields.get("_agent_injected") or fields.get("_harness_control")
            or (fields.get("trusted") is False and (
                fields.get("source") or fields.get("tool_gate_untrusted") is True))):
        return False
    content = message["content"]
    if isinstance(content, str):
        return _nonblank(content)
    return any(block["type"] != "text" or _nonblank(block.get("text")) for block in content)


def _select_record(indices, records, expected, session_token):
    index = indices.get(expected.message_id)
    if index is None:
        raise Conflict("Selected persisted source unavailable")
    actual = SourceReferenceV1(**records[index]["reference"])
    if (type(expected.format_version) is not int or expected.revision is not None
            or expected.session_incarnation != session_token or expected != actual):
        raise Conflict("Selected persisted source changed")
    return index


def read_context_snapshot(connection, authority, *, current_request, protected=()) -> dict:
    """Capture ordered, detached row evidence in the caller's read transaction."""
    if not isinstance(connection, sqlite3.Connection) or not isinstance(authority, RequestAuthority):
        raise ValueError("SQLite connection and sealed request authority required")
    if (type(current_request) is not SourceReferenceV1 or type(protected) is not tuple
            or any(type(ref) is not SourceReferenceV1 for ref in protected)):
        raise ValueError("Current and protected references must be exact persisted source references")
    if not connection.in_transaction or connection.execute("PRAGMA query_only").fetchone()[0] != 1:
        raise Conflict("Context capture requires an active query-only transaction")
    owner, session, request_id = principal(authority)
    # The first main database read pins a deferred transaction. Every source
    # or membership check below observes that same view.
    session_token = session_incarnation(connection, owner, session)
    if not _valid_incarnation(session_token):
        raise Conflict("Authoritative session incarnation unavailable")
    project, revision = _snapshot_project(connection, authority, owner, session)
    if not all(has_table(connection, name) for name in ("chat_messages", "b2_message_incarnations")):
        raise Conflict("Tracked chat history unavailable")

    records, indices = [], {}
    rows = connection.execute("""SELECT m.id,m.role,m.content,m.metadata,i.incarnation
        FROM main.chat_messages m LEFT JOIN main.b2_message_incarnations i ON i.message_id=m.id
        WHERE m.session_id=? ORDER BY m.timestamp,m.rowid""", (session,))
    try:
        for message_id, role, body, raw_metadata, message_token in rows:
            if (not _nonblank(message_id) or message_id in indices or not _valid_incarnation(message_token)
                    or role not in ("system", "user", "assistant", "tool") or not isinstance(body, str)):
                raise Conflict("Tracked chat row or its identity is unavailable")
            metadata = (json.loads(raw_metadata, object_pairs_hook=_metadata_object)
                        if raw_metadata is not None else None)
            if metadata is not None and not isinstance(metadata, dict):
                raise Conflict("Stored chat metadata is not an object")
            fields = metadata or {}
            for key, value in (("owner", owner), ("session_id", session), ("project_id", project)):
                if fields.get(key) is not None and fields[key] != value:
                    raise Conflict("Stored chat metadata conflicts with authoritative scope")
            reference = _source_reference(owner, session, message_id, role, body,
                                          metadata, session_token, message_token)
            indices[message_id] = len(records)
            records.append({"reference": asdict(reference), "body": body, "metadata": metadata,
                            "message": _native_message(role, body, fields)})

        current = _select_record(indices, records, current_request, session_token)
        if not _is_direct_request(records[current]["message"], records[current]["metadata"] or {}):
            raise Conflict("Current request must be a usable persisted direct user occurrence")
        required = sorted(_select_record(indices, records, ref, session_token) for ref in protected)
        if current in required or len(set(required)) != len(required):
            raise Conflict("Current and protected source occurrences must be distinct")

        snapshot = {"format_version": 1, "owner": owner, "session_id": session,
                    "session_incarnation": session_token, "request_id": request_id,
                    "project_id": project, "project_revision": revision, "records": records,
                    "current_request_index": current, "protected_indices": required}
        snapshot["snapshot_digest"] = _json_digest(snapshot)
        return snapshot
    except (ValueError, TypeError, RecursionError) as error:
        raise Conflict("Stored chat evidence unavailable for strict projection") from error


def require_context_snapshot_current(connection, authority, snapshot) -> None:
    """Compare complete row evidence using a caller-owned fresh read transaction."""
    if type(snapshot) is not dict:
        raise ValueError("Detached context snapshot must be a dict")
    try:
        records = snapshot["records"]

        def reference_at(index):
            if type(index) is not int or not 0 <= index < len(records):
                raise ValueError("Invalid source occurrence index")
            return SourceReferenceV1(**records[index]["reference"])

        current_request = reference_at(snapshot["current_request_index"])
        protected = tuple(reference_at(index) for index in snapshot["protected_indices"])
        supplied_digest = _json_digest({key: value for key, value in snapshot.items() if key != "snapshot_digest"})
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise Conflict("Detached context snapshot is invalid") from error
    current = read_context_snapshot(connection, authority, current_request=current_request, protected=protected)
    if supplied_digest != current["snapshot_digest"] or snapshot != current:
        raise Conflict("Detached context snapshot changed")
