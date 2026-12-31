from collections import Counter
import json
import logging
import os
import time
import uuid
import re
from typing import Any, Callable, List, Dict, Optional, Tuple, TypeVar
from datetime import datetime

from core.atomic_io import atomic_write_text, store_transaction

logger = logging.getLogger(__name__)

T = TypeVar("T")

_ACTIVE_STATUS = "active"


class MemoryStoreUnreadable(RuntimeError):
    """memory.json exists on disk but could not be read or parsed.

    "The contents are unknown" is categorically different from "there are no
    memories". A read-modify-write caller that conflates the two appends to an
    empty view and then persists it, destroying the whole store — the writes
    are atomic, so the loss is durable. Raised by
    :meth:`MemoryManager.load_all_for_update` so those callers fail closed.
    """


class SharedMemoryId(ValueError):
    """Several memories of one person have the same id, so it does not name one of them."""

    def __init__(self):
        super().__init__("Several memories share this ID, so the change could reach the wrong one. "
                         "Separate them on the memory page first.")


def only_memory(matches: List[Dict]) -> Dict | None:
    """The entry that ``matches`` stands for. The caller has already limited it to the owner.

    Restoring an older backup could store two entries under one id. Changing
    the first of them might change the wrong memory, so that is refused.
    """
    if not matches:
        return None
    if sum(entry.get("id") == matches[0].get("id") for entry in matches) > 1:
        raise SharedMemoryId()
    return matches[0]


def drop_memory(entries: List[Dict], entry: Dict) -> None:
    """Remove exactly this entry, not the first one that looks the same."""
    entries[:] = [other for other in entries if other is not entry]


def tokenize(text: str) -> List[str]:
    """Simple tokenizer that splits on whitespace and removes punctuation."""
    return [word.strip('.,!?";') for word in text.split()]

def add_memory_vector(vector, entry: Dict[str, Any], text: Optional[str] = None) -> None:
    """Add/refresh a memory in the vector index.

    ``MemoryVectorStore`` accepts owner/kind/status metadata; lightweight test
    doubles and older providers only accept ``(id, text)``. Keep both working
    and treat vector sync as best-effort: JSON remains the source of truth.
    """
    if vector is None or not getattr(vector, "healthy", True):
        return
    memory_id = entry.get("id")
    memory_text = text if text is not None else entry.get("text", "")
    if not memory_id or not memory_text:
        return
    metadata = {
        "owner": entry.get("owner"),
        "kind": entry.get("kind") or entry.get("category"),
        "status": entry.get("status"),
        "timestamp": entry.get("timestamp"),
        "session_id": entry.get("session_id") or entry.get("source_session_id"),
    }
    try:
        if getattr(vector, "supports_metadata", False):
            vector.add(memory_id, memory_text, metadata=metadata)
        else:
            vector.add(memory_id, memory_text)
    except Exception as e:
        logger.warning("Memory vector sync failed for %s: %s", memory_id, e)


def get_text_similarity(text1: str, text2: str) -> float:
    """Calculate Jaccard similarity between two texts."""
    if not text1 or not text2:
        return 0.0
    
    tokens1 = set(tokenize(text1.lower()))
    tokens2 = set(tokenize(text2.lower()))
    
    if not tokens1 and not tokens2:
        return 1.0
    if not tokens1 or not tokens2:
        return 0.0
        
    intersection = tokens1.intersection(tokens2)
    union = tokens1.union(tokens2)
    
    return len(intersection) / len(union)

# Enough to see how a fact changed, without letting one entry grow for ever.
HISTORY_LIMIT = 10


def _remember_earlier(entry: Dict, earlier: List[Dict]) -> None:
    history = [*(entry.get("history") or []), *earlier]
    history.sort(key=lambda item: item.get("until") or 0)
    entry["history"] = history[-HISTORY_LIMIT:]


def rewrite_memory(entry: Dict, text: str, *, reason: str, category: str = None) -> None:
    """Give an entry a new text and keep the text it replaces.

    ``reason`` is ``changed`` (the fact changed), ``edited`` (by hand) or
    ``merged``. The id, pin and use count stay, so nothing else has to follow.
    """
    text = text.strip()
    now = int(time.time())
    if text and text != entry.get("text"):
        _remember_earlier(entry, [{"text": entry.get("text", ""), "since": entry.get("timestamp"),
                                   "until": now, "reason": reason}])
        entry["text"] = text
        entry["timestamp"] = now
    if category:
        entry["category"] = category


def absorb_memory(entry: Dict, other: Dict) -> None:
    """Fold another entry about the same fact into this one. Its text stays in the history."""
    earlier = list(other.get("history") or [])
    if (other.get("text") or "").strip() and other.get("text") != entry.get("text"):
        earlier.append({"text": other["text"], "since": other.get("timestamp"),
                        "until": int(time.time()), "reason": "merged"})
    if earlier:
        _remember_earlier(entry, earlier)
    entry["uses"] = int(entry.get("uses") or 0) + int(other.get("uses") or 0)
    if other.get("pinned"):
        entry["pinned"] = True


class MemoryManager:
    def __init__(self, data_dir: str):
        self.memory_file = os.path.join(data_dir, "memory.json")
        self.ensure_file_exists()
        
    def extract_memory_from_chat(self, chat_history: List[Dict], session_id: str = None) -> List[Dict]:
        """
        Extract memory entries from chat history as a fallback when LLM fails.
        
        Args:
            chat_history: List of chat messages with 'role' and 'content' keys
            session_id: Optional session ID to associate with extracted memories
            
        Returns:
            List of memory entries with text, timestamp, and optional session_id
        """
        memories = []
        
        for msg in chat_history:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "assistant":
                content = str(msg.get("content", ""))
                lines = content.split('\n')
                
                for line in lines:
                    line = line.strip()
                    # Look for bullet points or numbered lists that might contain memories
                    if re.match(r'^[-*•]|\d+\.', line):
                        # Extract the text after the bullet/number. Group both
                        # markers so the capture applies to either — the previous
                        # `^[-*•]|\d+\.\s*(.*)` put the group on the numbered branch
                        # only, so a bullet line matched with group(1)=None and
                        # crashed on .strip().
                        text_match = re.match(r'^(?:[-*•]|\d+\.)\s*(.*)', line)
                        if text_match:
                            text = text_match.group(1).strip()
                            if text:
                                memories.append({
                                    "text": text,
                                    "timestamp": int(datetime.now().timestamp()),
                                    "session_id": session_id
                                })
                    # If we see a heading that suggests memories
                    elif re.search(r'memory|fact|note|remember', line, re.I):
                        pass
                    # If we see a clear separator or end
                    elif re.match(r'^={3,}|-{3,}|_{3,}', line):
                        pass
                        
        return memories
        
    def process_inline_memory_command(self, message: str) -> Tuple[bool, str]:
        """
        Check if a message is an inline memory command (e.g. "remember: X").
        
        Args:
            message: The user message to check
            
        Returns:
            Tuple of (is_command, extracted_text) where is_command is True if 
            the message matches the memory command pattern
        """
        # Pattern for memory commands: "remember: X", "memorize: X", "save: X", etc.
        pattern = r'^(?:remember|memorize|save|note|store)[:\-]?\s+(.+)$'
        match = re.match(pattern, message.strip(), re.IGNORECASE)
        
        if match:
            return True, match.group(1).strip()
        else:
            return False, ""
    
    def ensure_file_exists(self):
        """Create memory file if it doesn't exist."""
        @store_transaction(lambda: self.memory_file)
        def initialize():
            if not os.path.exists(self.memory_file) and not self._migrate_from_legacy():
                atomic_write_text(self.memory_file, "[]")

        if not os.path.exists(self.memory_file):
            initialize()

    def _read_entries(self) -> List[Dict]:
        """Parse the store, or raise :class:`MemoryStoreUnreadable`.

        Returns ``[]`` only when the file genuinely does not exist. Every other
        failure mode raises, so callers can tell "no memories" apart from
        "couldn't read the memories".
        """
        if not os.path.exists(self.memory_file):
            return []

        try:
            with open(self.memory_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except OSError as e:
            # PermissionError is an OSError (a scanner holding the file, a
            # permissions problem, bad media).
            raise MemoryStoreUnreadable(
                f"cannot read {self.memory_file}: {e}"
            ) from e
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            # Even when memory.txt remains, an existing JSON store is the
            # authoritative copy. Leave it intact for explicit recovery.
            raise MemoryStoreUnreadable(
                f"{self.memory_file} is not valid JSON: {e}"
            ) from e

        if not isinstance(data, list):
            raise MemoryStoreUnreadable(
                f"{self.memory_file} is not a JSON array (got {type(data).__name__})"
            )
        return self._validate_entries(data)

    def load_all(self) -> List[Dict]:
        """Load all memory entries from JSON file (unfiltered).

        Lenient by design: this feeds display, search, and context-injection
        paths, so an unreadable store degrades to an empty list rather than
        breaking chat. Never build a value from this that you intend to save
        back — use :meth:`load_all_for_update` for that.
        """
        try:
            return self._read_entries()
        except MemoryStoreUnreadable as e:
            logger.error("Error loading memory.json: %s", e)
            return []

    def load_all_for_update(self) -> List[Dict]:
        """Load for a read-modify-write cycle.

        Propagates :class:`MemoryStoreUnreadable` instead of degrading to ``[]``
        so a caller can never append to an empty view and persist it over a
        store that was only temporarily unreadable (issue #5673).
        """
        return self._read_entries()

    def change(self, edit: Callable[[List[Dict]], T]) -> T:
        """Apply ``edit`` to the stored entries and save them in one step.

        Requests, background jobs and the memory MCP server write to the same
        file. ``edit`` gets the current entries under a lock and changes the
        list in place, so no writer puts back an older copy. Keep model calls
        out of it: everyone else waits. An unreadable store raises
        :class:`MemoryStoreUnreadable`, and an exception saves nothing.
        """
        @store_transaction(lambda: self.memory_file)
        def apply() -> T:
            entries = self.load_all_for_update()
            before = json.dumps(entries, sort_keys=True)
            result = edit(entries)
            if json.dumps(entries, sort_keys=True) != before:
                self.save(entries)
            return result

        return apply()

    @staticmethod
    def is_active(entry: Dict) -> bool:
        """Whether an entry may still be injected into prompts or search."""
        if not isinstance(entry, dict):
            return False
        if (entry.get("status") or _ACTIVE_STATUS) != _ACTIVE_STATUS:
            return False
        return not entry.get("invalid_at")

    def load(self, owner: str = None, include_inactive: bool = False) -> List[Dict]:
        """Load memory entries, optionally filtered by owner."""
        entries = self.load_all()
        if not include_inactive:
            entries = [e for e in entries if self.is_active(e)]
        if owner is None:
            return entries
        return [e for e in entries if e.get("owner") == owner]

    def claim_ownerless(self, owner: str):
        """Assign all ownerless memory entries to the given owner."""
        def claim(entries: List[Dict]) -> int:
            ownerless = [entry for entry in entries if not entry.get("owner")]
            for entry in ownerless:
                entry["owner"] = owner
            return len(ownerless)

        try:
            claimed = self.change(claim)
        except MemoryStoreUnreadable as e:
            # Skip the sweep rather than rewrite the store from an unknown view.
            logger.error("Skipping ownerless claim, memory store unreadable: %s", e)
            return
        if claimed:
            logger.info("Claimed %d ownerless memories for %s", claimed, owner)
    
    def _validate_entries(self, entries: List[Dict]) -> List[Dict]:
        """Ensure all entries have required fields and provenance defaults."""
        validated = []
        now = int(time.time())
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            text = entry.get("text")
            if not isinstance(text, str) or not text.strip():
                logger.warning("Skipping memory entry without usable text: %r", entry.get("id"))
                continue
            if "id" not in entry:
                entry["id"] = str(uuid.uuid4())
            if "timestamp" not in entry:
                entry["timestamp"] = now
            try:
                entry["timestamp"] = int(entry["timestamp"])
            except (TypeError, ValueError):
                entry["timestamp"] = now
            if "source" not in entry:
                entry["source"] = "unknown"
            if "category" not in entry:
                entry["category"] = "fact"
            if "uses" not in entry:
                entry["uses"] = 0
            entry.setdefault("kind", entry.get("category") or "fact")
            entry.setdefault("status", _ACTIVE_STATUS)
            entry.setdefault("valid_from", entry["timestamp"])
            entry.setdefault("last_confirmed_at", entry["timestamp"])
            entry.setdefault("confidence", 1.0)
            entry.setdefault("sensitivity", "normal")
            entry.setdefault("scope", "global")
            validated.append(entry)
        return validated
    
    def _migrate_from_legacy(self) -> List[Dict]:
        """Migrate from old text format to JSON if needed."""
        legacy_path = os.path.join(os.path.dirname(self.memory_file), "memory.txt")
        if not os.path.exists(legacy_path):
            return []
            
        logger.info("Converting legacy memory.txt to new JSON format")
        try:
            with open(legacy_path, "r", encoding="utf-8") as f:
                lines = [ln.strip() for ln in f.readlines() if ln.strip()]
            
            entries = []
            for line in lines:
                entries.append({
                    "id": str(uuid.uuid4()),
                    "text": line,
                    "timestamp": int(time.time()),
                    "source": "user",
                    "category": "fact"
                })
            
            self.save(entries)
            return entries
        except Exception as e:
            logger.error("Failed to convert legacy memory: %s", e)
            return []
    
    def save(self, entries: List[Dict]):
        """Save memory entries to JSON file."""
        # Validate entries before saving
        for entry in entries:
            if "id" not in entry:
                entry["id"] = str(uuid.uuid4())
            if "timestamp" not in entry:
                entry["timestamp"] = int(time.time())
            if "source" not in entry:
                entry["source"] = "user"
            if "category" not in entry:
                entry["category"] = "fact"
        
        atomic_write_text(self.memory_file, json.dumps(entries, ensure_ascii=False, indent=2))
    
    def add_entry(
        self,
        text: str,
        source: str = "user",
        category: str = "fact",
        owner: str = None,
        *,
        session_id: str = None,
        confidence: float = 1.0,
        source_quote: str = None,
        source_message_id: str = None,
        sensitivity: str = "normal",
        scope: str = "global",
        status: str = _ACTIVE_STATUS,
    ) -> Dict:
        """Build a new memory entry.

        ``add_entry`` intentionally does not persist. Callers that need the
        canonical atomic write (dedupe + supersession + vector sync) should
        use :meth:`remember` instead.
        """
        if not text.strip():
            raise ValueError("Memory text cannot be empty")

        now = int(time.time())
        entry = {
            "id": str(uuid.uuid4()),
            "text": text.strip(),
            "timestamp": now,
            "source": source,
            "category": category,
            "kind": category,
            "uses": 0,
            "status": status,
            "valid_from": now,
            "last_confirmed_at": now,
            "confidence": confidence,
            "sensitivity": sensitivity,
            "scope": scope,
        }
        if owner:
            entry["owner"] = owner
        if session_id:
            entry["session_id"] = session_id
            entry["source_session_id"] = session_id
        if source_quote:
            entry["source_quote"] = source_quote
        if source_message_id:
            entry["source_message_id"] = source_message_id
        return entry

    def increment_uses(self, ids: List[str], *, records: List[Dict] | None = None) -> None:
        """Count only the injected revision. Legacy ID-only calls require a unique ID."""
        if not ids:
            return
        id_set = set(ids)

        def identity(row):
            return row.get("owner"), row.get("id")

        def bump(entries: List[Dict]) -> None:
            candidates = [row for row in entries if isinstance(row.get("id"), str) and row["id"] in id_set]
            counts = Counter(identity(row) for row in candidates)
            by_id = Counter(row["id"] for row in candidates)
            for entry in candidates:
                if records is None:
                    if by_id[entry["id"]] != 1:
                        continue
                elif counts[identity(entry)] != 1 or not any(
                        identity(row) == identity(entry) and row.get("text") == entry.get("text")
                        and row.get("timestamp") == entry.get("timestamp") for row in records):
                    continue
                entry["uses"] = int(entry.get("uses", 0) or 0) + 1

        try:
            self.change(bump)
        except MemoryStoreUnreadable as e:
            # Best-effort counter; never worth rewriting the store blind.
            logger.error("Skipping uses bump, memory store unreadable: %s", e)
    

    def get_relevant_memories(self, query: str, memories: list, threshold: float = 0.05, max_items: int = 8):
        """Get memories that are relevant to the query based on text similarity and semantic keyword matching."""
        if not memories or not query.strip():
            return []
            
        # Define keyword categories for semantic matching
        identity_words = ["name", "called", "identity", "myself"]
        contact_words = ["phone", "email", "address", "contact", "number", "where", "located", "reach"]
        preference_words = ["like", "prefer", "favorite", "want", "love", "hate", "dislike", "enjoy", "interested"]
        task_words = ["todo", "task", "remind", "meeting", "appointment", "schedule", "deadline"]
        fact_words = ["what", "when", "where", "how", "why", "explain", "describe", "information", "know"]
        
        query_lower = query.lower()
        query_words = set(re.findall(r'\w+', query_lower))
        query_tokens = set(tokenize(query_lower))
        
        # Determine query type based on keywords
        query_type = None
        if query_words.intersection(identity_words) or re.search(r'\bwho\s+am\s+i\b', query_lower):
            query_type = "identity"
        elif query_words.intersection(contact_words):
            query_type = "contact"
        elif query_words.intersection(preference_words):
            query_type = "preference"
        elif query_words.intersection(task_words):
            query_type = "task"
        elif query_words.intersection(fact_words):
            query_type = "fact"
        
        relevant = []
        # Every memory participates in the same ranking and threshold check.
        # Query type is a scoring hint, not an unconditional insertion path.
        for memory in memories:
            memory_text = memory["text"].lower()
            # Check if this is an identity memory (contains name patterns or identity indicators)
            is_identity = any([
                re.search(r'\b[A-Z][a-z]+ [A-Z][a-z]+\b', memory["text"]),
                any(word in memory_text for word in ["name is", "i'm", "i am", "called", "my name", "named", "call me"])
            ])
            memory_tokens = set(tokenize(memory_text))
            
            # Calculate base Jaccard similarity
            if not query_tokens or not memory_tokens:
                continue
                
            base_similarity = len(query_tokens & memory_tokens) / len(query_tokens | memory_tokens)
            final_score = base_similarity
            
            # Apply boosts based on semantic matching
            if query_type == "identity" and is_identity:
                # Keep explicit name/identity recall useful without outranking
                # a closer textual match or bypassing the caller's threshold.
                final_score = max(final_score * 1.3, 0.6)
            elif query_type == "contact":
                # Boost memories with contact information
                has_contact_info = any(word in memory_text for word in ["@gmail.com", "@", ".com", 
                                                                     "phone", "number", "address", 
                                                                     "http", "www", "tel:"])
                if has_contact_info:
                    final_score *= 1.4  # 40% boost for contact-related memories
            
            elif query_type == "preference":
                # Boost memories with preference indicators
                has_preference = any(word in memory_text for word in ["like", "love", "hate", "dislike", 
                                                                   "prefer", "favorite", "enjoy", "interested"])
                if has_preference:
                    final_score *= 1.3  # 30% boost for preference-related memories
            
            elif query_type == "task":
                # Boost memories with task indicators
                has_task = any(word in memory_text for word in ["todo", "task", "remind", "meeting", 
                                                              "appointment", "schedule", "deadline", "need to"])
                if has_task:
                    final_score *= 1.3  # 30% boost for task-related memories
            
            # Always consider exact phrase matches as highly relevant
            if query.lower() in memory["text"].lower():
                final_score = max(final_score, 0.8)  # Ensure high relevance for exact matches
            
            # Include memory if it meets threshold after boosts
            if final_score >= threshold:
                relevant.append((final_score, memory))
        
        # Sort by final score (descending) and return top matches
        relevant.sort(key=lambda x: x[0], reverse=True)
        return [mem for _, mem in relevant[:max_items]]
