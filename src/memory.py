
import json
import logging
import os
import time
import uuid
import re
from contextlib import contextmanager
from typing import Any, List, Dict, Optional, Tuple
from datetime import datetime

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

logger = logging.getLogger(__name__)


class MemoryStoreUnreadable(RuntimeError):
    """memory.json exists on disk but could not be read or parsed.

    "The contents are unknown" is categorically different from "there are no
    memories". A read-modify-write caller that conflates the two appends to an
    empty view and then persists it, destroying the whole store — the writes
    are atomic, so the loss is durable. Raised by
    :meth:`MemoryManager.load_all_for_update` so those callers fail closed.
    """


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


# ── Provenance / supersession helpers ──
#
# Memory used to be append-only at the record level: a corrected fact kept the
# old row beside the new one. These helpers identify the small set of slots
# where a later statement is unambiguously the current value (name, email,
# phone, location, one preference object). Callers use them to mark the old
# row superseded instead of silently retrieving both.

_ACTIVE_STATUS = "active"
_SUPERSEDED_STATUS = "superseded"


def _normalize_slot_value(value: str) -> str:
    value = re.sub(r"\s+", " ", str(value or "")).strip(" .,!?:;\"'`“”‘’")
    value = re.sub(r"^(?:the|a|an)\s+", "", value, flags=re.I)
    return value.lower()


def memory_fact_slot(text: str, category: str = "fact") -> Optional[Tuple[str, str]]:
    """Return ``(slot_key, normalized_value)`` for facts we can supersede.

    Only high-confidence slots are returned. Generic prose deliberately gets
    ``None`` so two unrelated memories are never collapsed by a loose token
    match. Preference slots key on the object ("coffee"), so a changed
    sentiment ("likes coffee" -> "dislikes coffee") supersedes while a
    different object ("likes tea") coexists.
    """
    raw = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    if not raw:
        return None

    patterns = (
        (r"\b(?:(?:the\s+)?user'?s?\s+)?(?:my\s+)?name\s+is\s+(.+)$", "identity:name"),
        (r"\b(?:call me|i am called|i'm called|user is called|user wants to be called)\s+(.+)$", "identity:name"),
    )
    for pattern, key in patterns:
        match = re.search(pattern, raw)
        if match:
            value = _normalize_slot_value(match.group(1))
            if value:
                return key, value

    email = re.search(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", raw)
    if email:
        return "contact:email", email.group(0).lower()
    email_text = re.search(r"\bemail(?:\s+is|\s*:)?\s+(.+)$", raw)
    if email_text:
        value = _normalize_slot_value(email_text.group(1))
        if value:
            return "contact:email", value

    if re.search(r"\b(?:phone|mobile|telephone|cell)\b", raw):
        digits = re.sub(r"\D", "", raw)
        if len(digits) >= 7:
            return "contact:phone", digits

    location = re.search(
        r"\b(?:user\s+)?(?:lives?|living|based|from)\s+in\s+(.+)$", raw
    )
    if location and (category or "").lower() in {"identity", "contact", "fact"}:
        value = _normalize_slot_value(location.group(1))
        if value:
            return "contact:location", value
    address = re.search(
        r"\b(?:user\s+)?(?:address|home)\s+is\s+(?:in\s+)?(.+)$", raw
    )
    if address:
        value = _normalize_slot_value(address.group(1))
        if value:
            return "contact:location", value

    preference = re.search(
        r"\b(?:user\s+)?(?:(don'?t|do\s+not|doesn'?t|does\s+not|not)\s+)?"
        r"(likes?|loves?|prefers?|enjoys?|dislikes?|hates?)\s+(.+)$",
        raw,
    )
    if preference and (category or "").lower() in {"preference", "fact"}:
        negated = preference.group(1)
        verb = preference.group(2).lower()
        obj = _normalize_slot_value(preference.group(3))
        if obj:
            if negated or verb.startswith(("dislike", "hate")):
                sentiment = "dislike"
            else:
                sentiment = verb.rstrip("s")
            return f"preference:{obj}", f"{sentiment}:{obj}"

    return None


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
        if not os.path.exists(self.memory_file):
            with open(self.memory_file, 'w', encoding='utf-8') as f:
                json.dump([], f, ensure_ascii=False, indent=2)
    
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
        except json.JSONDecodeError as e:
            # This is the branch that actually destroyed stores: the file reads
            # back fine, so nothing stops the save that follows. A truncated
            # memory.json is reachable because core/database.py rewrites it with
            # a plain open(..,"w") + json.dump during migration.
            #
            # Preserved behaviour: a corrupt store still gets one shot at the
            # pre-JSON memory.txt migration. Only raise when that finds nothing,
            # so we never report "empty" for a store we simply failed to parse.
            legacy = self._migrate_from_legacy()
            if legacy:
                return legacy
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

    @staticmethod
    def is_active(entry: Dict) -> bool:
        """Whether an entry may still be injected into prompts or search."""
        if not isinstance(entry, dict):
            return False
        if (entry.get("status") or _ACTIVE_STATUS) != _ACTIVE_STATUS:
            return False
        return not entry.get("invalid_at")

    def load(self, owner: str = None, include_inactive: bool = False) -> List[Dict]:
        """Load memory entries, optionally filtered by owner.

        Inactive (superseded/expired) rows stay in the JSON store so the old
        value remains auditable, but they must not be retrieved or injected.
        """
        entries = self.load_all()
        if not include_inactive:
            entries = [e for e in entries if self.is_active(e)]
        if owner is None:
            return entries
        return [e for e in entries if e.get("owner") == owner]

    def claim_ownerless(self, owner: str):
        """Assign all ownerless memory entries to the given owner."""
        try:
            entries = self.load_all_for_update()
        except MemoryStoreUnreadable as e:
            # Skip the sweep rather than rewrite the store from an unknown view.
            logger.error("Skipping ownerless claim, memory store unreadable: %s", e)
            return
        changed = False
        claimed = 0
        for entry in entries:
            if not entry.get("owner"):
                entry["owner"] = owner
                changed = True
                claimed += 1
        if changed:
            self.save(entries)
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
        """Save memory entries to JSON file.

        A unique temp path per writer prevents two processes from writing to
        the same ``memory.json.tmp`` and replacing each other's data. This
        does not replace a cross-process lock for read-modify-write cycles,
        but it removes the silent collision in the write itself.
        """
        entries = self._validate_entries(entries)

        tmp_file = f"{self.memory_file}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(entries, f, ensure_ascii=False, indent=2)
            os.replace(tmp_file, self.memory_file)
        finally:
            if os.path.exists(tmp_file):
                try:
                    os.remove(tmp_file)
                except OSError:
                    pass
    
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

    @contextmanager
    def store_lock(self):
        """Advisory cross-process lock for JSON read-modify-write cycles.

        The lock file lives beside ``memory.json``. POSIX ``flock`` is used so
        the app, MCP server, CLI, and scheduled tasks serialize their writes.
        Falling back to a no-op on platforms without ``fcntl`` keeps the
        manager usable for read-only or single-writer deployments.
        """
        lock_path = self.memory_file + ".lock"
        os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    try:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass

    @staticmethod
    def _same_owner(entry: Dict, owner: Optional[str]) -> bool:
        if owner is None:
            return not entry.get("owner")
        return entry.get("owner") == owner

    def classify_write(
        self,
        text: str,
        category: str,
        entries: List[Dict],
        owner: Optional[str] = None,
    ) -> Tuple[str, Optional[Dict]]:
        """Decide whether a write is an add, no-op, or supersession.

        Returns ``(action, target)`` where action is ``"add"``, ``"noop"``,
        or ``"supersede"``. Only active, same-owner rows are considered.
        """
        candidates = [
            entry for entry in entries
            if isinstance(entry, dict)
            and self.is_active(entry)
            and self._same_owner(entry, owner)
        ]

        text_lower = text.strip().lower()
        for entry in candidates:
            if str(entry.get("text", "")).strip().lower() == text_lower:
                return "noop", entry

        slot = memory_fact_slot(text, category)
        if slot is not None:
            slot_key, slot_value = slot
            for entry in candidates:
                existing_slot = memory_fact_slot(
                    entry.get("text", ""), entry.get("category", "fact")
                )
                if existing_slot is None or existing_slot[0] != slot_key:
                    continue
                if existing_slot[1] == slot_value:
                    return "noop", entry
                return "supersede", entry

        return "add", None

    def remember(
        self,
        text: str,
        *,
        owner: Optional[str] = None,
        session_id: Optional[str] = None,
        category: str = "fact",
        source: str = "user",
        confidence: float = 1.0,
        source_quote: Optional[str] = None,
        source_message_id: Optional[str] = None,
        sensitivity: str = "normal",
        scope: str = "global",
        vector=None,
    ) -> Tuple[Dict, str]:
        """Canonical single-record write.

        Loads strictly, classifies against the current owner's active rows,
        marks an old row superseded rather than overwriting it, saves once,
        and keeps the vector index in step. Returns ``(record, action)``.
        """
        with self.store_lock():
            entries = self.load_all_for_update()
            action, target = self.classify_write(text, category, entries, owner)

            if action == "noop" and target is not None:
                target["last_confirmed_at"] = int(time.time())
                self.save(entries)
                return target, "noop"

            entry = self.add_entry(
                text,
                source=source,
                category=category,
                owner=owner,
                session_id=session_id,
                confidence=confidence,
                source_quote=source_quote,
                source_message_id=source_message_id,
                sensitivity=sensitivity,
                scope=scope,
            )

            if action == "supersede" and target is not None:
                now = int(time.time())
                target["status"] = _SUPERSEDED_STATUS
                target["invalid_at"] = now
                target["superseded_by"] = entry["id"]

            entries.append(entry)
            self.save(entries)

        if vector is not None and getattr(vector, "healthy", True):
            try:
                if action == "supersede" and target is not None:
                    vector.remove(target["id"])
            except Exception as e:
                logger.warning("Memory vector remove failed for %s: %s", target.get("id") if target else "", e)
            add_memory_vector(vector, entry)

        return entry, action

    def increment_uses(self, ids: List[str]) -> None:
        """Bump the uses counter for each memory id. Called after a memory has
        actually been injected into a chat's context (not just retrieved)."""
        if not ids:
            return
        id_set = set(ids)
        with self.store_lock():
            try:
                entries = self.load_all_for_update()
            except MemoryStoreUnreadable as e:
                # Best-effort counter; never worth rewriting the store blind.
                logger.error("Skipping uses bump, memory store unreadable: %s", e)
                return
            changed = False
            for e in entries:
                if e.get("id") in id_set:
                    e["uses"] = int(e.get("uses", 0) or 0) + 1
                    changed = True
            if changed:
                self.save(entries)
    
    def find_duplicates(self, text: str, entries: List[Dict] = None) -> List[Dict]:
        """Find duplicate memory entries based on text content."""
        if entries is None:
            entries = self.load()

        text_lower = text.strip().lower()
        return [
            entry for entry in entries
            if isinstance(entry, dict)
            and str(entry.get("text", "")).strip().lower() == text_lower
        ]
            
    def categorize_memory_by_relevance(self, message: str, memories: list):
        """Categorize memories by type and relevance"""
        categories = {
            "contacts": [],
            "preferences": [],
            "facts": [],
            "tasks": []
        }
        
        msg_lower = message.lower()
        
        for mem in memories:
            text_lower = mem["text"].lower()
            
            # Contact info
            if any(word in text_lower for word in ["phone", "email", "address", "lives", "works"]):
                if any(word in msg_lower for word in ["contact", "phone", "address", "email"]):
                    categories["contacts"].append(mem)
            
            # Personal preferences
            elif any(word in text_lower for word in ["likes", "dislikes", "prefers", "favorite"]):
                if any(word in msg_lower for word in ["like", "prefer", "favorite", "want"]):
                    categories["preferences"].append(mem)
            
            # Tasks and todos
            elif any(word in text_lower for word in ["todo", "task", "remind", "meeting"]):
                if any(word in msg_lower for word in ["todo", "task", "schedule", "remind"]):
                    categories["tasks"].append(mem)
            
            # General facts - only if very relevant
            else:
                if get_text_similarity(message, mem["text"]) > 0.4:
                    categories["facts"].append(mem)
        
        return categories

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
