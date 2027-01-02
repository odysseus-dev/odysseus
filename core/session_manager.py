# core/session_manager.py
"""
Session management — all session business logic and DB operations.

This is the single place that handles:
- Loading/saving sessions to database
- Adding messages to sessions
- Session lifecycle (create, archive, delete)
"""

import hashlib
import json
import uuid
import logging
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Tuple

from sqlalchemy import func, text

from .database import Session as DbSession, ChatMessage as DbChatMessage, Document as DbDocument, SessionLocal, utcnow_naive
from .models import Session, ChatMessage
from src.attachment_refs import persistable_message_content
from src.owner_identity import owns_record
from src.upload_handler import reserve_message_upload_references

# Re-export singleton accessors from models for convenience
from .models import set_session_manager_instance, get_session_manager_instance

logger = logging.getLogger(__name__)


class HistoryConflictError(RuntimeError):
    """Raised when persisted session history changed before a conditional replace."""


def _db_dialect_name(db) -> Optional[str]:
    """Return the SQLAlchemy dialect name for a database session, or None if unavailable."""
    get_bind = getattr(db, "get_bind", None)
    if not callable(get_bind):
        return None
    bind = get_bind()
    dialect = getattr(bind, "dialect", None)
    name = getattr(dialect, "name", None)
    return name if isinstance(name, str) else None


def lock_db_session_row(db, session_id: str) -> None:
    """Acquire a row lock on the parent session row on non-SQLite backends."""
    dialect = _db_dialect_name(db)
    if dialect is not None and dialect != "sqlite":
        db.query(DbSession.id).filter(DbSession.id == session_id).with_for_update().first()


def _query_db_message_rows(db, session_id: str):
    """Query persisted chat_messages rows for revision hashing in stable DB order."""
    query = (
        db.query(
            DbChatMessage.id,
            DbChatMessage.role,
            DbChatMessage.content,
            DbChatMessage.timestamp,
            DbChatMessage.meta_data,
        )
        .filter(DbChatMessage.session_id == session_id)
    )
    if _db_dialect_name(db) == "sqlite":
        query = query.order_by(DbChatMessage.timestamp, text("rowid"))
    else:
        query = query.order_by(DbChatMessage.timestamp, DbChatMessage.id)
    return query.all()


def _hash_db_message_rows(session_id: str, rows) -> str:
    """Compute a deterministic SHA-256 digest over ordered persisted chat_messages rows."""
    digest = hashlib.sha256()
    digest.update(f"v1:{session_id}:{len(rows)}\n".encode("utf-8"))
    for msg_id, role, content, ts, meta_data in rows:
        ts_str = (
            _message_timestamp_iso(ts)
            if isinstance(ts, datetime)
            else (str(ts) if ts is not None else "")
        )
        entry = json.dumps(
            [msg_id, role, content, ts_str, meta_data],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        digest.update(entry.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _compute_db_history_state(
    db,
    session_id: str,
    *,
    session_verified: bool = False,
) -> Optional[Tuple[str, List[str]]]:
    """Return (revision_digest, row_ids) for a session's persisted messages, or None if missing."""
    if not session_verified:
        exists = db.query(DbSession.id).filter(DbSession.id == session_id).first()
        if exists is None:
            return None
    rows = _query_db_message_rows(db, session_id)
    return _hash_db_message_rows(session_id, rows), [row[0] for row in rows]


def _compute_db_history_revision(
    db,
    session_id: str,
    *,
    session_verified: bool = False,
) -> Optional[str]:
    """Return a deterministic revision digest for a session's persisted messages, or None if missing."""
    state = _compute_db_history_state(db, session_id, session_verified=session_verified)
    return state[0] if state is not None else None


@dataclass(frozen=True)
class SessionDeletionV1:
    owner: str
    session_id: str


def _message_timestamp_iso(value: Optional[datetime]) -> Optional[str]:
    """Return a stable ISO timestamp for chat message metadata."""
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def _parse_msg_content(raw):
    """Parse message content from DB — deserialises JSON arrays back to lists
    (multimodal content with image/audio attachments)."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.startswith('[{') and '"type"' in raw:
        try:
            parsed = json.loads(raw)
            # Only treat as serialized multimodal content when EVERY element is
            # a dict whose "type" is a recognized content-block kind. Otherwise a
            # plain text message that merely *looks* like a JSON array of objects
            # (e.g. a user pasting an API schema/sample with a "type" field) was
            # silently parsed back into a list, destroying the original string.
            _BLOCK_TYPES = {
                "text", "image", "image_url", "audio", "input_audio",
                "input_image", "document", "file",
            }
            if (isinstance(parsed, list) and parsed
                    and all(isinstance(p, dict) and p.get("type") in _BLOCK_TYPES
                            for p in parsed)):
                return parsed
        except (json.JSONDecodeError, ValueError):
            pass
    return raw


def _seeded_thinking_mode(endpoint_url: str, model: str) -> str:
    """Starting thinking mode for a new chat: the model's saved setting, else "off"."""
    try:
        from src.model_profiles import supports_user_thinking_toggle
        if not supports_user_thinking_toggle(model):
            return "off"
        from src.model_customization import seed_thinking_mode
        return seed_thinking_mode(endpoint_url, model) or "off"
    except Exception:
        logger.warning("Could not read model customizations for a new chat", exc_info=True)
        return "off"


class SessionManager:
    """
    Manages chat sessions with database persistence.

    Usage:
        manager = SessionManager()
        session = manager.create_session(id, name, url, model)
        manager.add_message(session.id, ChatMessage("user", "hello"))
        session = manager.get_session(session_id)
    """

    def __init__(self, sessions_file: str = None, *, on_session_deleted=None):
        # sessions_file kept for backward compat, not used
        self.sessions: Dict[str, Session] = {}
        self.upload_handler = None
        self._on_session_deleted = on_session_deleted
        self.load_sessions()

    def get_history_revision(self, session_id: str) -> Optional[str]:
        """Return the current persisted DB history revision digest, or None if missing."""
        db = SessionLocal()
        try:
            return _compute_db_history_revision(db, session_id)
        finally:
            db.close()

    def capture_history_revision(self, session_id: str, ram_history=None) -> str:
        """Capture the DB history revision and ensure RAM includes every persisted row.

        Raises ``KeyError`` when the session does not exist in the database and
        ``HistoryConflictError`` when the database has persisted message row IDs
        that are missing from ``ram_history``.
        """
        db = SessionLocal()
        try:
            state = _compute_db_history_state(db, session_id)
        finally:
            db.close()
        if state is None:
            raise KeyError(f"Session {session_id} not found")
        revision, db_row_ids = state
        if ram_history is not None:
            ram_ids = set()
            for msg in ram_history:
                if isinstance(msg, ChatMessage):
                    meta = msg.metadata
                elif isinstance(msg, dict):
                    meta = msg.get("metadata")
                else:
                    meta = getattr(msg, "metadata", None)
                if isinstance(meta, dict):
                    msg_id = meta.get("_db_id")
                    if msg_id is not None:
                        ram_ids.add(msg_id)
            if any(row_id not in ram_ids for row_id in db_row_ids):
                raise HistoryConflictError(
                    f"Session {session_id} has persisted messages missing from in-memory history"
                )
        return revision

    def _session_deleted(self, owner, session_id):
        """Notify an explicitly supplied listener of a committed owned delete."""
        listener = getattr(self, "_on_session_deleted", None)
        if listener is None or not isinstance(owner, str) or not owner or owner != owner.strip().casefold():
            return
        try:
            listener(SessionDeletionV1(owner, session_id))
        except Exception:
            # A listener failure cannot change the already committed delete.
            logger.warning("Committed session deletion notification failed", exc_info=True)

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def load_sessions(self):
        """Load recent session METADATA from the database — messages are
        hydrated on demand by `get_session`. Previously this walked every
        message of every session into RAM at boot, which on a long-running
        personal-server box could be tens of thousands of rows held forever
        in `self.sessions`.
        """
        db = SessionLocal()
        try:
            db_sessions = db.query(DbSession).filter(
                DbSession.archived == False,
                DbSession.is_incognito == False,
                DbSession.messages.any(),
            ).order_by(DbSession.last_accessed.desc()).limit(100).all()

            # message_count is derived metadata and can drift after interrupted
            # or legacy writes. Count only the bounded discovery set so startup
            # remains metadata-only while lazy hydration sees an authoritative
            # positive count for every discovered non-empty session.
            message_counts = {}
            if db_sessions:
                message_counts = dict(
                    db.query(DbChatMessage.session_id, func.count(DbChatMessage.id))
                    .filter(DbChatMessage.session_id.in_([row.id for row in db_sessions]))
                    .group_by(DbChatMessage.session_id)
                    .all()
                )

            loaded_count = 0
            from src.secret_storage import SecretDecryptionError
            for db_session in db_sessions:
                try:
                    session = self._db_to_session_meta(db_session)
                    if session is not None:
                        session.message_count = message_counts[db_session.id]
                        self.sessions[db_session.id] = session
                        loaded_count += 1
                except SecretDecryptionError:
                    logger.error(
                        "Cannot decrypt stored headers for session %s; skipping startup hydration without modifying row",
                        db_session.id,
                    )
                    continue
                except Exception as e:
                    logger.error("Error loading session %s (%s)", db_session.id, type(e).__name__)
                    continue

            logger.info(f"Loaded {loaded_count} session(s) (metadata only)")

        except Exception as e:
            logger.error(f"Error loading sessions: {e}")
            self.sessions = {}
        finally:
            db.close()

    def _db_to_session_meta(self, db_session: DbSession) -> Optional[Session]:
        """Build a Session with empty history. `get_session` will hydrate
        messages from the DB on first read."""
        headers = db_session.headers
        if headers is None:
            headers = {}
        elif isinstance(headers, str):
            from src.secret_storage import decrypt_json_strict
            headers = decrypt_json_strict(headers, context=f"sessions.headers[{db_session.id}]")
        session = Session(
            id=db_session.id,
            name=db_session.name,
            endpoint_url=db_session.endpoint_url,
            model=db_session.model,
            rag=db_session.rag,
            archived=db_session.archived,
            headers=headers,
            history=[],
            owner=getattr(db_session, "owner", None),
            is_important=getattr(db_session, "is_important", False) or False,
            is_incognito=bool(getattr(db_session, "is_incognito", False)),
            memory_extraction_enabled=getattr(db_session, "memory_extraction_enabled", True) is not False,
            memory_injection_enabled=getattr(db_session, "memory_injection_enabled", True) is not False,
            skill_injection_enabled=getattr(db_session, "skill_injection_enabled", True) is not False,
            thinking_mode=getattr(db_session, "thinking_mode", "") or "off",
            temperature_override=getattr(db_session, "temperature_override", None),
            max_tokens_override=getattr(db_session, "max_tokens_override", None),
            cwd=getattr(db_session, "cwd", None) or None,
            endpoint_id=getattr(db_session, "endpoint_id", None) or None,
        )
        session.message_count = getattr(db_session, "message_count", 0) or 0
        return session

    def _db_to_session(self, db_session: DbSession, db) -> Optional[Session]:
        """Convert a database session to a Session object."""
        history = []

        # Try relationship first, then direct query
        if db_session.messages:
            for db_msg in db_session.messages:
                meta = json.loads(db_msg.meta_data) if db_msg.meta_data else {}
                if meta is None: meta = {}
                meta['_db_id'] = db_msg.id
                meta.setdefault('timestamp', _message_timestamp_iso(db_msg.timestamp))
                history.append(ChatMessage(
                    role=db_msg.role,
                    content=_parse_msg_content(db_msg.content),
                    metadata=meta,
                ))
        else:
            db_messages = db.query(DbChatMessage).filter(
                DbChatMessage.session_id == db_session.id
            ).order_by(DbChatMessage.timestamp).all()

            for db_msg in db_messages:
                meta = json.loads(db_msg.meta_data) if db_msg.meta_data else {}
                if meta is None: meta = {}
                meta['_db_id'] = db_msg.id
                meta.setdefault('timestamp', _message_timestamp_iso(db_msg.timestamp))
                history.append(ChatMessage(
                    role=db_msg.role,
                    content=_parse_msg_content(db_msg.content),
                    metadata=meta,
                ))

        if not history:
            return None

        # Parse headers strictly (never silently discard unreadable encrypted headers)
        headers = db_session.headers
        if headers is None:
            headers = {}
        elif isinstance(headers, str):
            from src.secret_storage import decrypt_json_strict
            headers = decrypt_json_strict(headers, context=f"sessions.headers[{db_session.id}]")

        session = Session(
            id=db_session.id,
            name=db_session.name,
            endpoint_url=db_session.endpoint_url,
            model=db_session.model,
            rag=db_session.rag,
            archived=db_session.archived,
            headers=headers,
            history=history,
            owner=getattr(db_session, 'owner', None),
            is_important=getattr(db_session, 'is_important', False) or False,
            is_incognito=bool(getattr(db_session, 'is_incognito', False)),
            memory_extraction_enabled=getattr(db_session, 'memory_extraction_enabled', True) is not False,
            memory_injection_enabled=getattr(db_session, 'memory_injection_enabled', True) is not False,
            skill_injection_enabled=getattr(db_session, 'skill_injection_enabled', True) is not False,
            thinking_mode=getattr(db_session, "thinking_mode", "") or "off",
            temperature_override=getattr(db_session, "temperature_override", None),
            max_tokens_override=getattr(db_session, "max_tokens_override", None),
            cwd=getattr(db_session, "cwd", None) or None,
            endpoint_id=getattr(db_session, "endpoint_id", None) or None,
        )

        # The rows just loaded are the whole transcript, so they — not the
        # denormalized sessions.message_count column — are the truth for this
        # cached object. get_session's hydration gate compares against this
        # number; seeding it from a drifted column would ask for a reload that
        # can never close the gap.
        session.message_count = len(history)
        return session

    # ------------------------------------------------------------------
    # Message operations
    # ------------------------------------------------------------------

    def add_message(self, session_id: str, message: ChatMessage):
        """
        Add a message to a session and persist to database.

        Updates the authoritative history list and persists through this
        manager directly so tests and temporary managers do not depend on the
        process-wide session-manager singleton.

        Args:
            session_id: Session ID
            message: ChatMessage to add
        """
        session = self.get_session(session_id)
        session.history.append(message)
        session._history = session.history
        session.message_count = len(session.history)

        self._persist_message(session_id, message)

    def add_stream_message(self, session: Session, message: ChatMessage, identity) -> bool:
        """Persist a stream response to its original row, then publish it to history."""
        if not self._persist_message(session.id, message, expected_identity=identity):
            return False
        session.history.append(message)
        session.message_count = len(session.history)
        return True

    def add_d13_user_message(self, session: Session, message: ChatMessage, identity, authority, store):
        """Return the exact tracked occurrence only after the insert commits."""
        from os.path import samefile
        from src.agent_runtime.durability.contracts import Conflict
        from src.agent_runtime.durability.sources import resolve_source

        if message.role != "user" or identity[0] != authority.owner or not identity[1]:
            raise Conflict("Tracked direct user ingress required")

        def read_inserted_source(connection, message_id):
            database = next(path for _, name, path in connection.execute("PRAGMA database_list")
                            if name == "main")
            if not database or not samefile(database, store.ownership.database_path):
                raise Conflict("D13 ingress and Runtime must use the same storage domain")
            source = resolve_source(connection, authority, message_id)
            if (source.role != "user" or source.body != message.content
                    or not source.reference.session_incarnation
                    or not source.reference.message_incarnation):
                raise Conflict("Committed source would lose prepared request evidence")
            return source.reference

        reference = self._persist_message(session.id, message, expected_identity=identity,
                                          read_inserted_source=read_inserted_source)
        if reference is False:
            raise Conflict("Session changed before committing the request")
        session.history.append(message)
        session.message_count = len(session.history)
        return reference

    def _persist_message(self, session_id: str, message: ChatMessage, *, expected_identity=None,
                         read_inserted_source=None):
        """Persist a single message to the database."""
        db = SessionLocal()
        try:
            query = db.query(DbSession).filter(DbSession.id == session_id)
            dialect = _db_dialect_name(db)
            if expected_identity is not None and dialect == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            elif dialect is not None and dialect != "sqlite":
                query = query.with_for_update()
            db_session = query.first()
            if expected_identity is not None and (
                db_session is None or db_session.incarnation != expected_identity[1]
                or not owns_record(expected_identity[0], db_session.owner)
            ):
                return False
            if db_session is None:
                # A stream/tool callback can outlive a session delete. Do not
                # create a chat_messages row with no parent session; also drop
                # any stale cached session so later writes fail closed too.
                self.sessions.pop(session_id, None)
                logger.warning("Dropping message for deleted session %s", session_id)
                return

            missing_upload_id = reserve_message_upload_references(
                getattr(self, "upload_handler", None),
                getattr(db_session, "owner", None),
                message.content,
                message.metadata,
                db=db,
            )
            if missing_upload_id:
                raise ValueError(
                    f"Referenced upload is no longer available: {missing_upload_id}"
                )

            msg_id = str(uuid.uuid4())
            msg_time = datetime.utcnow()
            if message.metadata is None:
                message.metadata = {}
            message.metadata.setdefault('timestamp', _message_timestamp_iso(msg_time))
            # Multimodal content may contain provider data URLs for the live
            # model call. Persist only readable text plus attachment references
            # so chat_messages/FTS do not duplicate upload bytes.
            _content = persistable_message_content(message.content, message.metadata)
            db_message = DbChatMessage(
                id=msg_id,
                session_id=session_id,
                role=message.role,
                content=_content,
                meta_data=json.dumps(message.metadata) if message.metadata else None,
                timestamp=msg_time,
            )
            db.add(db_message)

            if expected_identity is not None:
                # Count before flush and include the message staged above.
                with db.no_autoflush:
                    db_session.message_count = 1 + db.query(DbChatMessage).filter(
                        DbChatMessage.session_id == session_id
                    ).count()
            elif session_id in self.sessions:
                db_session.message_count = len(self.sessions[session_id].history)
            else:
                db_session.message_count = 0
            _now = datetime.now(timezone.utc)
            db_session.last_accessed = _now
            # Clean "last conversation" timestamp — only bumped here on a
            # real message persist, so it powers an accurate "Last active"
            # sort that ignores renames / model swaps / mere opens.
            db_session.last_message_at = _now

            reference = None
            if read_inserted_source is not None:
                db.flush()
                connection = db.connection().connection.driver_connection
                reference = read_inserted_source(connection, msg_id)
            db.commit()

            # Store DB ID on the in-memory message for edit/delete by ID
            message.metadata['_db_id'] = msg_id

            logger.debug(f"Persisted message to session {session_id}")
            return reference if read_inserted_source is not None else True

        except Exception as e:
            db.rollback()
            if read_inserted_source is not None:
                raise
            logger.error(f"Error persisting message: {e}")
            return False
        finally:
            db.close()

    @staticmethod
    def load_durable_context(
        connection,
        owner: str,
        session_id: str,
        *,
        upto_message_id: Optional[str] = None,
    ) -> list[dict]:
        """Project owned persisted chat history on the holder's read snapshot."""
        if upto_message_id is not None:
            cutoff = connection.execute(
                """SELECT m.timestamp, m.rowid
                FROM main.chat_messages m JOIN main.sessions s ON s.id=m.session_id
                WHERE m.id=? AND s.id=? AND s.owner=?""",
                (upto_message_id, session_id, owner),
            ).fetchone()
            if cutoff is None:
                raise ValueError("Persisted cutoff message not found in owned session")
            cutoff_ts, cutoff_rowid = cutoff
            rows = connection.execute(
                """SELECT m.id,m.role,m.content,m.metadata,m.timestamp
                FROM main.chat_messages m JOIN main.sessions s ON s.id=m.session_id
                WHERE s.id=? AND s.owner=?
                  AND (m.timestamp < ? OR (m.timestamp = ? AND m.rowid <= ?))
                ORDER BY m.timestamp,m.rowid""",
                (session_id, owner, cutoff_ts, cutoff_ts, cutoff_rowid),
            )
        else:
            rows = connection.execute("""SELECT m.id,m.role,m.content,m.metadata,m.timestamp
                FROM main.chat_messages m JOIN main.sessions s ON s.id=m.session_id
                WHERE s.id=? AND s.owner=? ORDER BY m.timestamp,m.rowid""", (session_id, owner))
        history = []
        for message_id, role, content, metadata, timestamp in rows:
            fields = json.loads(metadata) if metadata is not None else {}
            if not isinstance(fields, dict):
                raise ValueError("Invalid persisted chat history metadata")
            fields["_db_id"] = message_id
            if isinstance(timestamp, str):
                timestamp = datetime.fromisoformat(timestamp)
            fields.setdefault("timestamp", _message_timestamp_iso(timestamp))
            history.append(ChatMessage(role, _parse_msg_content(content), fields))
        session = Session(id=session_id, owner=owner, name="", endpoint_url="", model="", history=history)
        return session.get_context_messages()

    def save_message_durable(self, store, cursor, ticket, message: ChatMessage, *, result_key: str):
        """Explicit B2 save, with one history/control transaction and commit ack.

        No existing caller is enrolled. The store owns the DBAPI transaction;
        this history owner reserves existing upload references, writes the real
        message and verifies its exact owner/session/payload. Cache and _db_id
        publication happen only after acknowledged COMMIT. A failed/ambiguous
        save invalidates cache and propagates, rather than falling back to the
        legacy best-effort append path.
        """
        from copy import deepcopy
        import hashlib
        from src.agent_runtime.durability.contracts import Conflict, text
        from src.agent_runtime.durability.store import principal
        from src.upload_handler import extract_internal_upload_ids
        from src.attachment_refs import attachment_refs_from_metadata

        owner, session_id, _ = principal(ticket.authority)
        text(result_key, "preallocated durable message key")
        if not isinstance(message, ChatMessage) or message.role != "assistant":
            raise Conflict("Durable result save requires an actual assistant message")
        metadata = deepcopy(message.metadata) if message.metadata is not None else {}
        if not isinstance(metadata, dict):
            raise ValueError("Durable message metadata must be a JSON object")
        prior_id = metadata.pop("_db_id", None)
        if prior_id is not None and prior_id != result_key:
            raise Conflict("Message already binds a different persisted identity")
        if not isinstance(message.content, (str, list)):
            raise ValueError("Durable message requires supported persistable content")
        # Reuse the existing media owner; never persist provider data URLs.
        content = persistable_message_content(message.content, metadata)
        upload_ids = extract_internal_upload_ids(content) | extract_internal_upload_ids(metadata)
        upload_ids.update(ref["attachment_id"] for ref in attachment_refs_from_metadata(metadata) if ref.get("attachment_id"))
        if upload_ids and getattr(self, "upload_handler", None) is None:
            raise Conflict("Durable attachment save requires the real upload reservation owner")
        metadata_json = json.dumps(metadata, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        payload = {"version": 1, "owner": owner, "session_id": session_id,
                   "result_key": result_key, "role": message.role,
                   "content": content, "metadata": metadata}
        payload_digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                                   ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()

        def verify(connection, reference, expected_owner, expected_session, expected_digest):
            if (expected_owner, expected_session, expected_digest, reference) != (owner, session_id, payload_digest, result_key):
                return False
            row = connection.execute("""SELECT m.role,m.content,m.metadata FROM chat_messages m
                JOIN sessions s ON s.id=m.session_id WHERE m.id=? AND m.session_id=? AND s.owner=?""",
                                     (reference, session_id, owner)).fetchone()
            if row is None or row[0] != message.role or row[1] != content:
                return False
            try:
                if json.loads(row[2] or "{}") != metadata:
                    return False
            except (ValueError, TypeError):
                return False
            missing = reserve_message_upload_references(getattr(self, "upload_handler", None), owner, content, metadata)
            if missing:
                raise ValueError(f"Referenced upload is no longer available: {missing}")
            return True

        def write(connection, key):
            missing = reserve_message_upload_references(getattr(self, "upload_handler", None), owner, content, metadata)
            if missing:
                raise ValueError(f"Referenced upload is no longer available: {missing}")
            if connection.execute("SELECT 1 FROM chat_messages WHERE id=?", (key,)).fetchone():
                raise Conflict("Message key exists without this execution's save acknowledgment")
            saved_at = utcnow_naive().isoformat(sep=" ")
            connection.execute("""INSERT INTO chat_messages(id,session_id,role,content,metadata,timestamp)
                VALUES (?,?,?,?,?,?)""", (key, session_id, message.role, content, metadata_json, saved_at))
            changed = connection.execute("""UPDATE sessions SET
                message_count=(SELECT COUNT(*) FROM chat_messages WHERE session_id=?),
                last_accessed=?,last_message_at=? WHERE id=? AND owner=?""",
                (session_id, saved_at, saved_at, session_id, owner)).rowcount
            if changed != 1:
                raise Conflict("Session unavailable during durable result save")
            return key

        try:
            updated, acknowledgment = store.save_in_transaction(
                cursor, ticket, result_key=result_key, payload_digest=payload_digest,
                write=write, verify=verify)
        except BaseException:
            self.sessions.pop(session_id, None)
            raise
        # Reload rather than publish a separately mutable duplicate history.
        self.sessions.pop(session_id, None)
        message.metadata = {**metadata, "_db_id": acknowledgment.committed_ref}
        return updated, acknowledgment

    def verify_durable_result(self, connection, reference, owner, session_id, payload_digest, *, verify_attachments=None):
        """Verify a saved result at finalization/inspection without repairing it.

        The caller supplies a transaction/snapshot. Missing/deleted/changed
        content is unavailable, including after later history compaction.
        """
        import hashlib
        row = connection.execute("""SELECT m.role,m.content,m.metadata FROM chat_messages m
            JOIN sessions s ON s.id=m.session_id WHERE m.id=? AND m.session_id=? AND s.owner=?""",
                                 (reference, session_id, owner)).fetchone()
        if row is None:
            return False
        try:
            metadata = json.loads(row[2] or "{}")
            payload = {"version": 1, "owner": owner, "session_id": session_id,
                       "result_key": reference, "role": row[0], "content": row[1], "metadata": metadata}
            actual = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                              ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()
        except (ValueError, TypeError):
            return False
        if actual != payload_digest:
            return False
        from src.upload_handler import extract_internal_upload_ids
        from src.attachment_refs import attachment_refs_from_metadata
        uploads = extract_internal_upload_ids(row[1]) | extract_internal_upload_ids(metadata)
        uploads.update(ref["attachment_id"] for ref in attachment_refs_from_metadata(metadata) if ref.get("attachment_id"))
        if uploads and (verify_attachments is None or verify_attachments(owner, frozenset(uploads)) is not True):
            return False
        # Pure inspection must not reserve/touch upload access times. The
        # strict save already acknowledged its reservation; present attachment
        # availability requires an explicit pure checker from the upload owner.
        return True

    def truncate_messages(self, session_id: str, keep_count: int) -> bool:
        """Truncate session history, keeping only the first `keep_count` messages."""
        session = self.get_session(session_id)

        if keep_count < 0:
            return False

        db = SessionLocal()
        try:
            session_query = db.query(DbSession).filter(DbSession.id == session_id)
            dialect = _db_dialect_name(db)
            if dialect is not None and dialect != "sqlite":
                session_query = session_query.with_for_update()
            db_session = session_query.first()

            db_messages = db.query(DbChatMessage).filter(
                DbChatMessage.session_id == session_id
            ).order_by(DbChatMessage.timestamp).all()

            deleted = 0
            for msg in db_messages[keep_count:]:
                db.delete(msg)
                deleted += 1

            if db_session:
                # keep_count can exceed the real message total (e.g. the AI tool
                # defaults to keep_count=10 on a short session); message_count must
                # track the rows that actually remain, not the requested cap.
                db_session.message_count = min(keep_count, len(db_messages))
                db_session.updated_at = datetime.now(timezone.utc)

            db.commit()

            # Update in-memory
            session.history = session.history[:keep_count]
            session._history = session.history

            logger.info(f"Truncated session {session_id} to {keep_count} messages")
            return True

        except Exception as e:
            logger.error(f"Error truncating session: {e}")
            db.rollback()
            return False
        finally:
            db.close()

    def replace_messages(
        self,
        session_id: str,
        messages: list,
        *,
        expected_revision: Optional[str] = None,
    ) -> bool:
        """Replace a session's persisted and in-memory history atomically.

        When ``expected_revision`` is provided, the revision check and row
        replacement execute inside one write transaction before touching cached
        RAM. Raises ``KeyError`` if the session row no longer exists and
        ``HistoryConflictError`` if persisted history changed since the snapshot.
        """
        session = None
        if expected_revision is None:
            session = self.get_session(session_id)

        db = SessionLocal()
        try:
            dialect = _db_dialect_name(db)
            if expected_revision is not None and dialect == "sqlite":
                # Start the SQLite write transaction before reading so revision
                # compare and replacement cannot interleave with concurrent writes.
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")

            query = db.query(DbSession).filter(DbSession.id == session_id)
            if dialect is not None and dialect != "sqlite":
                query = query.with_for_update()
            db_session = query.first()
            if db_session is None:
                db.rollback()
                if expected_revision is not None:
                    raise KeyError(f"Session {session_id} not found")
                logger.warning("Cannot replace history for missing session %s", session_id)
                return False

            if expected_revision is not None:
                live_revision = _compute_db_history_revision(
                    db, session_id, session_verified=True
                )
                if live_revision != expected_revision:
                    db.rollback()
                    raise HistoryConflictError(
                        f"Session {session_id} history changed before replacement"
                    )

            # Reserve every incoming attachment before removing any durable
            # message row. reserve_upload() shares the upload lifecycle lock
            # with cleanup, so an upload cannot be deleted between this
            # ownership check/access touch and the replacement transaction.
            # A failed reservation must leave the existing transcript intact.
            for message in messages:
                missing_upload_id = reserve_message_upload_references(
                    getattr(self, "upload_handler", None),
                    getattr(db_session, "owner", None),
                    message.content,
                    message.metadata,
                    db=db,
                )
                if missing_upload_id:
                    raise ValueError(
                        f"Referenced upload is no longer available: {missing_upload_id}"
                    )

            db.query(DbChatMessage).filter(DbChatMessage.session_id == session_id).delete()
            now = datetime.now(timezone.utc)
            staged_updates = []
            for i, message in enumerate(messages):
                msg_id = str(uuid.uuid4())
                db_message = DbChatMessage(
                    id=msg_id,
                    session_id=session_id,
                    role=message.role,
                    # Mirrors _persist_message: keep raw media bytes out of the
                    # persisted transcript and search index.
                    content=persistable_message_content(message.content, message.metadata),
                    meta_data=json.dumps(message.metadata) if message.metadata else None,
                    timestamp=now + timedelta(microseconds=i),
                )
                db.add(db_message)
                staged_updates.append((message, msg_id))

            db_session.message_count = len(messages)
            db_session.updated_at = now
            db_session.last_accessed = now
            db_session.last_message_at = now

            db.commit()

            # Update live message identities and session history only after
            # the database transaction has committed successfully. If commit
            # fails, rollback preserves original persisted rows and retained
            # in-memory messages remain completely unmutated.
            for message, msg_id in staged_updates:
                if message.metadata is None:
                    message.metadata = {}
                message.metadata["_db_id"] = msg_id

            cached_session = session if session is not None else self.sessions.get(session_id)
            if cached_session is not None:
                cached_session.history = list(messages)
                cached_session._history = cached_session.history
                cached_session.message_count = len(messages)
            logger.info("Replaced session %s history with %d messages", session_id, len(messages))
            return True
        except HistoryConflictError:
            db.rollback()
            raise
        except KeyError:
            db.rollback()
            if expected_revision is not None:
                raise
            logger.error("Error replacing session history: missing key", exc_info=True)
            return False
        except Exception as e:
            logger.error("Error replacing session history: %s", e)
            db.rollback()
            return False
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Session CRUD
    # ------------------------------------------------------------------

    def get_session(self, session_id: str) -> Session:
        """Get a session by ID, loading complete DB history when needed.

        Sessions seeded by ``load_sessions`` start with empty history, and a
        cached session can also become partially stale. Refresh metadata first,
        then hydrate whenever the cached transcript is short of the stored rows.
        Model-send routes enter through this method before building context,
        while paginated display history reads SQLite directly.

        The gate compares against ``sync_session_metadata``'s reconciled count
        (the real ``chat_messages`` total), never the denormalized column, so a
        hydrate always closes the gap and the next read is a cache hit.
        """
        if session_id not in self.sessions:
            self._load_session_from_db(session_id)

        # Keep model/endpoint metadata fresh. Endpoint deletion can clear the
        # DB row while a session object is still cached in RAM. Refreshing first
        # also exposes the authoritative message count before completeness is
        # checked.
        self.sync_session_metadata(session_id)

        cached = self.sessions[session_id]
        cached_count = len(cached.history or [])
        stored_count = int(getattr(cached, "message_count", 0) or 0)
        if cached_count < stored_count:
            self._load_session_from_db(session_id)

        # Update last_accessed
        self._touch_session(session_id)

        return self.sessions[session_id]

    def sync_session_metadata(self, session_id: str) -> bool:
        """Refresh non-message session fields from the DB into the cached object.

        ``message_count`` is reconciled against the real ``chat_messages`` rows
        rather than copied from the denormalized ``sessions.message_count``
        column. That column drifts in normal operation — ``_persist_message``
        swallows a failed insert but ``add_message`` has already appended in
        memory, so the next successful persist writes rows+1, and a persist for
        an uncached session writes 0. Hydration keys off this number: a
        drifted-high column would reload the whole transcript on every warm
        read, and a drifted-low one would leave the model a truncated one.
        """
        session = self.sessions.get(session_id)
        if session is None:
            return False
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session is None:
                return False
            headers = db_session.headers
            if headers is None:
                headers = {}
            elif isinstance(headers, str):
                from src.secret_storage import decrypt_json_strict
                headers = decrypt_json_strict(headers, context=f"sessions.headers[{session_id}]")
            session.name = db_session.name
            session.endpoint_url = db_session.endpoint_url or ""
            session.endpoint_id = getattr(db_session, "endpoint_id", None) or None
            session.model = db_session.model or ""
            session.headers = headers
            session.rag = db_session.rag
            session.archived = db_session.archived
            session.owner = getattr(db_session, "owner", None)
            session.is_important = getattr(db_session, "is_important", False) or False
            session.is_incognito = bool(getattr(db_session, "is_incognito", False))
            session.cwd = getattr(db_session, "cwd", None) or None
            session.thinking_mode = getattr(db_session, "thinking_mode", "") or "off"
            session.temperature_override = getattr(db_session, "temperature_override", None)
            session.max_tokens_override = getattr(db_session, "max_tokens_override", None)
            session.message_count = (
                db.query(DbChatMessage)
                .filter(DbChatMessage.session_id == session_id)
                .count()
            )
            return True
        except Exception as e:
            from src.secret_storage import SecretStorageError
            if isinstance(e, SecretStorageError):
                logger.error(
                    "Cannot decrypt stored headers while syncing session %s; preserving ciphertext",
                    session_id,
                )
                raise
            logger.error("Error syncing session metadata %s (%s)", session_id, type(e).__name__)
            return False
        finally:
            db.close()

    def _load_session_from_db(self, session_id: str):
        """Hydrate a single session (with messages) from the database."""
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session is None:
                raise KeyError(f"Session {session_id} not found")

            session = self._db_to_session(db_session, db)
            if session:
                self.sessions[session_id] = session
            else:
                # No messages — fall back to metadata-only entry so callers
                # don't crash on KeyError for empty sessions.
                meta = self._db_to_session_meta(db_session)
                if meta is None:
                    raise KeyError(f"Session {session_id} could not be loaded")
                self.sessions[session_id] = meta

        except KeyError:
            raise
        except Exception as e:
            logger.error(f"Error loading session {session_id}: {e}")
            raise
        finally:
            db.close()

    def _touch_session(self, session_id: str):
        """Update last_accessed timestamp."""
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                db_session.last_accessed = datetime.now(timezone.utc)
                db.commit()
        except Exception as e:
            logger.error(f"Error updating last_accessed: {e}")
            db.rollback()
        finally:
            db.close()

    def create_session(
        self,
        session_id: str,
        name: str,
        endpoint_url: str,
        model: str,
        rag: bool = False,
        owner: str = None,
        cwd: str = None,
        headers: Optional[Dict[str, str]] = None,
        endpoint_id: Optional[str] = None,
        is_incognito: bool = False,
    ) -> Session:
        """Create a new session and save to database."""
        from src.chatgpt_subscription import is_chatgpt_subscription_base
        session_headers = {} if is_chatgpt_subscription_base(endpoint_url) else dict(headers or {})
        endpoint_id = (endpoint_id or "").strip() or None
        thinking_mode = _seeded_thinking_mode(endpoint_url, model)
        incognito_flag = bool(is_incognito)
        db = SessionLocal()
        try:
            db_session = DbSession(
                id=session_id,
                name=name,
                endpoint_url=endpoint_url,
                model=model,
                rag=rag,
                is_incognito=incognito_flag,
                headers=session_headers,
                owner=owner,
                cwd=cwd or None,
                endpoint_id=endpoint_id,
                thinking_mode=thinking_mode,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc)
            )
            db.add(db_session)
            db.commit()

            session = Session(
                id=session_id,
                name=name,
                endpoint_url=endpoint_url,
                model=model,
                rag=rag,
                is_incognito=incognito_flag,
                headers=session_headers,
                owner=owner,
                cwd=cwd or None,
                endpoint_id=endpoint_id,
                thinking_mode=thinking_mode,
            )

            self.sessions[session_id] = session
            return session

        except Exception as e:
            db.rollback()
            logger.error(f"Error creating session: {e}")
            raise
        finally:
            db.close()

    def delete_session(self, session_id: str, *, delete_images: bool = False) -> bool:
        """Permanently delete a session and all its messages."""
        db = SessionLocal()
        deleted_owner = None
        try:
            # Lock the parent session row before child rows on non-SQLite backends
            # so delete_session matches replace_messages lock ordering.
            session_query = db.query(DbSession).filter(DbSession.id == session_id)
            dialect = _db_dialect_name(db)
            if dialect is not None and dialect != "sqlite":
                session_query = session_query.with_for_update()
            db_session = session_query.first()

            try:
                from src.session_image_cleanup import cleanup_session_images, preserve_session_images
                if delete_images:
                    cleanup_session_images(session_id, db=db)
                else:
                    preserve_session_images(session_id, db=db)
            except Exception as e:
                logger.warning(f"Image cleanup failed while deleting session {session_id}: {e}")

            # Detach documents so they survive as orphans in the library
            db.query(DbDocument).filter(DbDocument.session_id == session_id).update(
                {DbDocument.session_id: None}, synchronize_session=False
            )

            # Delete messages
            db.query(DbChatMessage).filter(DbChatMessage.session_id == session_id).delete()

            # Clean up session_projects binding if present (defense-in-depth)
            try:
                from core.database import SessionProject
                db.query(SessionProject).filter(SessionProject.session_id == session_id).delete()
            except Exception as e:
                logger.debug(f"session_projects cleanup: {e}")

            if db_session:
                deleted_owner = db_session.owner
                db.delete(db_session)

            # Drop the in-memory copy even when there is no DB row. A "ghost"
            # session lives only here (never persisted, or its row was removed
            # out-of-band); without this it can never be cleared and keeps
            # 404ing on every operation (issue #1044).
            removed_in_memory = session_id in self.sessions

            if db_session or removed_in_memory:
                # Commit the document-detach / message-delete above (a no-op when
                # the ghost had no rows) together with the session delete.
                db.commit()
                self.sessions.pop(session_id, None)
                logger.info(f"Deleted session {session_id}")
            else:
                return False

        except Exception as e:
            logger.error(f"Error deleting session: {e}")
            db.rollback()
            return False
        finally:
            db.close()
        self._session_deleted(deleted_owner, session_id)
        return True

    # ------------------------------------------------------------------
    # Session updates
    # ------------------------------------------------------------------

    def update_session_name(self, session_id: str, name: str):
        """Update session name."""
        if session_id not in self.sessions:
            return

        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                db_session.name = name
                db_session.updated_at = datetime.now(timezone.utc)
                db.commit()
                self.sessions[session_id].name = name
        except Exception as e:
            db.rollback()
            logger.error(f"Error updating session name: {e}")
            raise
        finally:
            db.close()

    def archive_session(self, session_id: str):
        """Archive a session."""
        if session_id not in self.sessions:
            return

        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                db_session.archived = True
                db_session.updated_at = datetime.now(timezone.utc)
                db.commit()
                self.sessions[session_id].archived = True
        except Exception as e:
            db.rollback()
            logger.error(f"Error archiving session: {e}")
            raise
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def get_sessions_for_user(self, username: Optional[str] = None) -> Dict[str, Session]:
        """Return sessions for a specific user (or all if username is None)."""
        if username is None:
            return self.sessions
        return {
            sid: s for sid, s in self.sessions.items()
            if s.owner == username
        }

    def save_sessions(self):
        """No-op for DB compatibility."""

    def ensure_task_session(self, session_id: str, name: str, endpoint_url: str, model: str, owner: str = None, task: object = None) -> Session:
        """Create a task session if it doesn't exist, or return the existing one.

        Unlike create_session, this checks the cache first and does NOT
        overwrite an existing in-memory session. The task scheduler must
        use this instead of direct dict assignment.
        """
        if session_id in self.sessions:
            return self.sessions[session_id]

        session = self.create_session(session_id, name, endpoint_url, model, owner=owner)
        if task is not None:
            task.session_id = session_id
        return session

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------
