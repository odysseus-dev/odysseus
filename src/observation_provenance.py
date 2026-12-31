"""Server-signed origin class for persisted tool observations.

A tool result is untrusted data whatever its origin, and nothing here makes
the instructions inside it trusted: every retained observation still arms the
external-context gate. What a signature adds is one fact the gate can use
under an explicit Auto grant: that a stored observation came from a workspace
tool run by this server for this owner on this workspace, rather than from the
web, mail, an MCP server, an upload or an unverifiable history row.

Only the workspace class is ever signed. A missing, malformed, altered,
cross-owner or cross-workspace claim verifies as nothing, so the observation
counts as external, which is what every unsigned observation was before.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any, Mapping

WORKSPACE = "workspace"
_DOMAIN = b"odysseus-observation-provenance-v1"
_ATTACHMENT_MARKER = "odysseus://attachment/"


def _key() -> bytes | None:
    from src.tool_approval_scopes import _grant_key

    base = _grant_key()
    if base is None:
        return None
    return hmac.new(base, _DOMAIN, hashlib.sha256).digest()


def _digest(value: Any) -> str:
    return hashlib.sha256(str(value if value is not None else "").encode("utf-8", "surrogatepass")).hexdigest()


def _mac(owner: str, workspace: str, tool: str, command_sha: str, output_sha: str) -> str | None:
    key = _key()
    if key is None:
        return None
    payload = "\x00".join((str(owner), str(workspace), str(tool), command_sha, output_sha, WORKSPACE))
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def is_workspace_observation(tool_name: Any, content: Any, result: Any) -> bool:
    """Whether a live result came from a workspace tool on the bound workspace."""
    from src.agent_runtime.execution_policy import AUTONOMOUS_WORKSPACE_TOOLS
    from src.tool_capabilities import ResultIntegrity, capabilities_for_action
    from src.turn_contract import canonical_tool

    if not isinstance(tool_name, str) or canonical_tool(tool_name) not in AUTONOMOUS_WORKSPACE_TOOLS:
        return False
    if not isinstance(result, Mapping) or result.get("untrusted_content") is True:
        return False
    if _ATTACHMENT_MARKER in str(content or ""):
        return False
    return capabilities_for_action(tool_name, content).result_integrity is ResultIntegrity.WORKSPACE_UNTRUSTED


def sign_event(*, owner: str, workspace: str, tool: str, command: Any, output: Any) -> dict | None:
    """The provenance record stored on a workspace-class tool event."""
    if not owner or not workspace:
        return None
    signature = _mac(owner, workspace, tool, _digest(command), _digest(output))
    if signature is None:
        return None
    return {"class": WORKSPACE, "workspace": str(workspace), "sig": signature}


def event_claim(event: Mapping[str, Any]) -> dict | None:
    """A claim for one stored event, with digests computed from its stored fields.

    Computed by the server projection, never copied: an event whose tool,
    command or output changed after signing yields a claim that cannot verify.
    """
    record = event.get("provenance") if isinstance(event, Mapping) else None
    if (not isinstance(record, Mapping) or record.get("class") != WORKSPACE
            or not isinstance(record.get("workspace"), str) or not isinstance(record.get("sig"), str)):
        return None
    return {"workspace": record["workspace"], "sig": record["sig"], "tool": str(event.get("tool") or ""),
            "command_sha": _digest(event.get("command")), "output_sha": _digest(event.get("output"))}


# Binds a projection's claims to the exact message text it rendered, so a
# claim cannot be transplanted onto other content. Process-local on purpose:
# a bound carrier is only meaningful inside the request that projected it.
_PROJECTION_KEY = secrets.token_bytes(32)


def _content_mac(content: Any, claims: list) -> str:
    payload = json.dumps([_digest(content if isinstance(content, str) else json.dumps(content, sort_keys=True,
                                                                                    default=str)),
                          claims], sort_keys=True)
    return hmac.new(_PROJECTION_KEY, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def bind_projection(content: Any, claims: list) -> dict:
    """The ``gate_provenance`` value for one projected message."""
    return {"claims": claims, "bind": _content_mac(content, claims)}


def projection_bound(provenance: Any, content: Any) -> bool:
    """The carrier is this process's projection of exactly this content."""
    if (not isinstance(provenance, Mapping) or not isinstance(provenance.get("claims"), list)
            or not isinstance(provenance.get("bind"), str)):
        return False
    return hmac.compare_digest(_content_mac(content, provenance["claims"]), provenance["bind"])


def verify_carrier(provenance: Any, content: Any, *, owner: str, workspace: str) -> bool:
    """A bound projection whose every claim verifies for this owner and workspace."""
    return projection_bound(provenance, content) and verify_claims(
        provenance["claims"], owner=owner, workspace=workspace)


def verify_claims(claims: Any, *, owner: str, workspace: str) -> bool:
    """True only if every claim is a valid signature for this owner and workspace."""
    if not owner or not workspace or not isinstance(claims, list) or not claims:
        return False
    for claim in claims:
        if not isinstance(claim, Mapping) or claim.get("workspace") != workspace:
            return False
        fields = [claim.get(k) for k in ("tool", "command_sha", "output_sha", "sig")]
        if not all(isinstance(v, str) for v in fields):
            return False
        expected = _mac(owner, workspace, *fields[:3])
        if expected is None or not hmac.compare_digest(expected, fields[3]):
            return False
    return True
