"""src/evolving_memory_provider.py

Provider adapter connecting Odysseus memory interfaces to EvolvingMemoryStore (D8).
"""

from __future__ import annotations

import logging
from inspect import iscoroutine, iscoroutinefunction
from typing import Any, Callable, Dict, List, Optional

from src.evolving_memory import (
    EvolvingMemoryStore,
    MemoryScope,
    MemorySourceType,
    MemoryStatus,
    MemoryType,
    VersionedMemoryEntry,
    _ManualMemoryScope,
)
from src.memory_provider import (
    MemoryProvider,
    MemoryRecord,
    MemorySearchHit,
)
from src.memory import MemoryStoreUnreadable

logger = logging.getLogger(__name__)


def _category_to_memory_type(cat: str) -> MemoryType:
    c = (cat or "").lower().strip()
    if c in ("user_profile", "identity", "bio", "profile"):
        return MemoryType.USER_PROFILE
    if c in ("preference", "pref", "likes", "dislikes"):
        return MemoryType.PREFERENCE
    if c in ("episodic", "event", "occurrence"):
        return MemoryType.EPISODIC
    if c in ("procedural", "skill", "workflow", "instruction", "rule"):
        return MemoryType.PROCEDURAL
    if c in ("project", "repo", "architecture"):
        return MemoryType.PROJECT
    return MemoryType.FACT


def _entry_to_record(entry: VersionedMemoryEntry, *, scoped: bool = False) -> MemoryRecord:
    meta = dict(entry.metadata)
    if scoped:
        meta.pop("conflicting_ids", None)
    meta["memory_type"] = entry.memory_type.value
    meta["scope"] = entry.scope.value
    meta["version"] = entry.version
    meta["status"] = entry.status.value
    meta["provenance"] = entry.provenance.to_dict()
    meta["untrusted_context"] = True
    meta["execution_authority"] = False
    if entry.project_id:
        meta["project_id"] = entry.project_id
    if entry.supersedes_id:
        meta["supersedes_id"] = entry.supersedes_id
    if entry.conflicting_ids:
        meta["conflicting_ids"] = list(entry.conflicting_ids)

    return MemoryRecord(
        id=entry.id,
        text=entry.text,
        timestamp=int(entry.created_at),
        category=entry.memory_type.value,
        source=entry.provenance.source_type.value,
        owner=entry.owner,
        session_id=entry.provenance.source_session_id,
        metadata=meta,
    )


class EvolvingMemoryProvider(MemoryProvider):
    """Odysseus memory provider backed by EvolvingMemoryStore."""

    provider_id = "evolving_memory"
    display_name = "Odysseus Evolving Memory"

    def __init__(
        self,
        store: EvolvingMemoryStore,
        vector_store: Optional[Any] = None,
        authorized_owner: Optional[str] = None,
    ):
        if authorized_owner is not None and (not isinstance(authorized_owner, str) or not authorized_owner):
            raise ValueError("authorized_owner must be a non-empty string or None")
        self.store = store
        self.vector_store = vector_store
        # Bound once at construction and read-only afterwards, so a provider
        # shared between requests can never be re-pointed at another owner.
        # The integration owner must create one provider per request from the
        # existing sealed authority (this string is not authentication).
        self._authorized_owner = authorized_owner
        self._manual_scope: Optional[_ManualMemoryScope] = None
        self._verify_project: Optional[Callable[[str, str], bool]] = None

    @property
    def authorized_owner(self) -> Optional[str]:
        return self._authorized_owner

    def for_owner(self, owner: str) -> "EvolvingMemoryProvider":
        """A new provider over the same store and index, bound to ``owner``."""
        return EvolvingMemoryProvider(self.store, self.vector_store, authorized_owner=owner)

    def for_scope(
        self,
        owner: str,
        *,
        project_id: Optional[str] = None,
        verify_project: Optional[Callable[[str, str], bool]] = None,
    ) -> "EvolvingMemoryProvider":
        """Bind trusted ingress for explicit manual operations over the same stores."""
        if not isinstance(owner, str) or not owner.strip():
            raise PermissionError("A trusted owner is required for manual memory.")
        if project_id is not None and (
            not isinstance(project_id, str) or not project_id.strip() or not callable(verify_project)
            or iscoroutinefunction(verify_project)
            or iscoroutinefunction(getattr(verify_project, "__call__", None))
        ):
            raise PermissionError("A verified current project binding requires a synchronous verifier.")
        provider = self.for_owner(owner)
        provider._manual_scope = _ManualMemoryScope(project_id)
        provider._verify_project = verify_project
        return provider

    def _resolve_owner(self, owner: Optional[str]) -> str:
        """Resolve trusted caller identity before accessing primary or derived state."""
        if self.authorized_owner is not None:
            if owner is not None and owner != self.authorized_owner:
                raise PermissionError("Caller owner conflicts with the provider's authorized owner.")
            return self.authorized_owner
        if not isinstance(owner, str) or not owner:
            raise PermissionError("An explicitly bound or caller-supplied non-empty owner is required.")
        return owner

    def _authorize_operation(self, owner: Optional[str]) -> str:
        owner = self._resolve_owner(owner)
        if self._manual_scope is not None and self._manual_scope.project_id is not None:
            verify = self._verify_project
            if verify is None:
                raise PermissionError("A verified current project binding is required.")
            result = verify(owner, self._manual_scope.project_id)
            if iscoroutine(result):
                result.close()
            if result is not True:
                raise PermissionError("The current project binding is unavailable or revoked.")
        return owner

    def _check_project_filter(self, project_id: Optional[str]) -> None:
        if self._manual_scope is not None and project_id is not None and (
            not isinstance(project_id, str) or project_id != self._manual_scope.project_id
        ):
            raise PermissionError("Requested project is outside the authorized memory scope.")

    async def remember(
        self,
        text: str,
        *,
        owner: Optional[str] = None,
        session_id: Optional[str] = None,
        category: str = "fact",
        source: str = "user",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> MemoryRecord:
        owner = self._authorize_operation(owner)

        mem_type = _category_to_memory_type(category)
        meta = metadata or {}
        project_id = meta.get("project_id")
        self._check_project_filter(project_id)
        if self._manual_scope is not None and source != "user":
            raise PermissionError("Scoped memory writes require explicit user input.")
        scope = MemoryScope.PROJECT if project_id else MemoryScope.USER
        source_type = (
            MemorySourceType.USER_EXPLICIT
            if source == "user"
            else MemorySourceType.AGENT_EXTRACTED
        )
        confidence = meta.get("confidence", 1.0 if source == "user" else 0.75)

        entry = self.store.add_memory(
            text=text,
            owner=owner,
            memory_type=mem_type,
            scope=scope,
            project_id=project_id,
            source_type=source_type,
            confidence=confidence,
            session_id=session_id,
            evidence_text=meta.get("evidence_text"),
            metadata=meta,
            scoped_result=self._manual_scope is not None,
        )

        if self.vector_store and getattr(self.vector_store, "healthy", False):
            try:
                self.vector_store.add(entry.id, entry.text)
            except Exception as e:
                logger.debug("Optional vector index update failed: %s", e)

        return _entry_to_record(entry, scoped=self._manual_scope is not None)

    async def correct(
        self,
        memory_id: str,
        corrected_text: str,
        *,
        owner: Optional[str] = None,
        reason: str = "User correction",
    ) -> MemoryRecord:
        owner = self._authorize_operation(owner)
        new_entry = self.store.correct_memory(
            existing_id=memory_id,
            corrected_text=corrected_text,
            owner=owner,
            reason=reason,
            manual_scope=self._manual_scope,
        )
        if self.vector_store and getattr(self.vector_store, "healthy", False):
            try:
                self.vector_store.delete(memory_id)
                self.vector_store.add(new_entry.id, new_entry.text)
            except Exception as e:
                logger.debug("Optional vector update during correction failed: %s", e)

        return _entry_to_record(new_entry, scoped=self._manual_scope is not None)

    async def recall(
        self,
        query: str,
        *,
        owner: Optional[str] = None,
        top_k: int = 5,
        project_id: Optional[str] = None,
    ) -> List[MemorySearchHit]:
        owner = self._authorize_operation(owner)
        self._check_project_filter(project_id)
        if self._manual_scope is not None:
            project_id = self._manual_scope.project_id

        results = self.store.recall(
            query=query,
            owner=owner,
            project_id=project_id,
            top_k=top_k,
            vector_store=self.vector_store,
            manual_scope=self._manual_scope,
        )

        hits: List[MemorySearchHit] = []
        for res in results:
            rec = _entry_to_record(res.entry, scoped=self._manual_scope is not None)
            hits.append(
                MemorySearchHit(
                    memory=rec,
                    provider_id=self.provider_id,
                    score=res.score,
                )
            )
        return hits

    async def list_memories(
        self,
        *,
        owner: Optional[str] = None,
        limit: int = 100,
        project_id: Optional[str] = None,
    ) -> List[MemoryRecord]:
        owner = self._authorize_operation(owner)
        self._check_project_filter(project_id)
        if self._manual_scope is not None:
            project_id = self._manual_scope.project_id

        entries = self.store.list_memories(
            owner=owner,
            project_id=project_id,
            status=MemoryStatus.ACTIVE,
            limit=limit,
            manual_scope=self._manual_scope,
        )
        return [_entry_to_record(entry, scoped=self._manual_scope is not None) for entry in entries]

    async def delete(self, memory_id: str, *, owner: Optional[str] = None) -> bool:
        owner = self._authorize_operation(owner)

        ok = self.store.delete_memory(memory_id=memory_id, owner=owner, manual_scope=self._manual_scope)
        if ok and self.vector_store is not None:
            result = self.store.reconcile_derived_index(
                self.vector_store, owner=owner, reindex_active=False, manual_scope=self._manual_scope,
            )
            if result.get("failed_tombstones"):
                raise MemoryStoreUnreadable("Primary deletion committed; derived-index purge incomplete. Retry deletion.")
        return ok

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "evolving_memory_recall",
                    "description": "Recall personal, project, or procedural memories relevant to a query.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Search query or concept to recall"},
                            "project_id": {"type": "string", "description": "Optional project identifier to narrow scope"},
                            "limit": {"type": "integer", "description": "Max results to return (default 5)"},
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "evolving_memory_correct",
                    "description": "Explicitly correct an outdated or inaccurate memory with user authorization.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "memory_id": {"type": "string", "description": "ID of memory to supersede"},
                            "corrected_text": {"type": "string", "description": "Corrected factual text"},
                            "reason": {"type": "string", "description": "Reason for the correction"},
                        },
                        "required": ["memory_id", "corrected_text"],
                    },
                },
            },
        ]

    async def handle_tool_call(self, name: str, arguments: Dict[str, Any]) -> Any:
        # Sealed authority enforcement:
        # Model-supplied arguments cannot choose or forge the acting owner.
        if not self.authorized_owner:
            raise PermissionError("EvolvingMemoryProvider requires an explicitly bound authorized owner.")
        if not isinstance(arguments, dict):
            raise ValueError("Memory tool arguments must be an object")

        arg_owner = arguments.get("owner")
        if arg_owner is not None and arg_owner != self.authorized_owner:
            raise PermissionError("Model argument owner conflicts with authorized owner.")
        owner = self.authorized_owner
        provider = self if self._manual_scope is not None else self.for_scope(owner)
        if name == "evolving_memory_recall":
            hits = await provider.recall(
                query=arguments.get("query", ""),
                owner=owner,
                top_k=arguments.get("limit", 5),
                project_id=arguments.get("project_id"),
            )
            return [
                {
                    "id": h.memory.id,
                    "text": h.memory.text,
                    "category": h.memory.category,
                    "score": h.score,
                    "version": h.memory.metadata.get("version", 1),
                    "scope": h.memory.metadata["scope"],
                    "project_id": h.memory.metadata.get("project_id"),
                    "provenance": h.memory.metadata["provenance"],
                    "untrusted_context": True,
                    "execution_authority": False,
                }
                for h in hits
            ]
        elif name == "evolving_memory_correct":
            provider._check_project_filter(arguments.get("project_id"))
            memory_id = arguments.get("memory_id")
            if not isinstance(memory_id, str) or not memory_id:
                raise ValueError("Correction requires a non-empty memory_id")
            rec = await provider.correct(
                memory_id=memory_id,
                corrected_text=arguments.get("corrected_text"),
                owner=owner,
                reason=str(arguments.get("reason", "Tool correction")),
            )
            return {"status": "corrected", "new_id": rec.id, "version": rec.metadata.get("version", 2)}

        raise KeyError(f"Tool {name} not supported by {self.provider_id}")
