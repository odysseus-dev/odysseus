"""Operation fence encoding shared by the Store and read-only inventory."""
from dataclasses import dataclass
import json

from .contracts import EvidenceError, canonical_json


@dataclass(frozen=True)
class DispatchFence:
    capability_revision: str
    project_id: str | None
    conflict_keys: tuple[str, ...]

    def encode(self) -> str:
        return canonical_json({
            "version": 1, "capability_revision": self.capability_revision,
            "project_id": self.project_id, "write_keys": list(self.conflict_keys),
        })

    @classmethod
    def decode(cls, encoded: str) -> "DispatchFence":
        try:
            value = json.loads(encoded)
            keys = value["write_keys"]
            revision, project = value["capability_revision"], value["project_id"]
            if (type(value["version"]) is not int or value["version"] != 1
                    or not isinstance(revision, str) or not revision
                    or (project is not None and (not isinstance(project, str) or not project))
                    or not isinstance(keys, list) or not keys
                    or any(not isinstance(key, str) or not key for key in keys)
                    or len(keys) != len(set(keys))):
                raise ValueError("Invalid operation fence fields")
            fence = cls(revision, project, tuple(keys))
            if fence.encode() != encoded:
                raise ValueError("Noncanonical operation fence")
        except (TypeError, ValueError, KeyError) as error:
            raise EvidenceError("Invalid durable operation fence") from error
        return fence


def grant_payload(action_id, claim, disposition, encoded_fence):
    payload = {"action_id": action_id, "claim": claim, "evidence_disposition": disposition}
    if encoded_fence is not None:
        DispatchFence.decode(encoded_fence)
        payload["fence"] = json.loads(encoded_fence)
    return payload


def entry_payload(action_id, grant_seq):
    return {"action_id": action_id, "grant_seq": grant_seq}
