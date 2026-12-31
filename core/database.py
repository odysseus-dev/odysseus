import os
import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse
from uuid import uuid4
from sqlalchemy import DDL, event, create_engine, Column, String, Text, Boolean, DateTime, Integer, Float, ForeignKey, JSON, Index, func, inspect, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.types import TypeDecorator
from sqlalchemy.ext.declarative import declarative_base, declared_attr
from sqlalchemy.orm import relationship, sessionmaker, backref, deferred
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.expression import FunctionElement

from src.owner_identity import is_local_operator
from src.runtime_paths import get_app_root
from core import database_stats as _database_stats
from core.platform_compat import IS_WINDOWS, lock_private_folder, safe_chmod

logger = logging.getLogger(__name__)

# Create base class for declarative models
Base = declarative_base()


def utcnow_naive() -> datetime:
    """Return naive UTC for existing DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class _UtcTimestampServerDefault(FunctionElement):
    """Keep the existing SQLite wire format with portable external DDL."""
    type = DateTime()
    inherit_cache = True


@compiles(_UtcTimestampServerDefault)
def _compile_utc_timestamp_default(element, compiler, **kwargs):
    return "CURRENT_TIMESTAMP"


@compiles(_UtcTimestampServerDefault, "sqlite")
def _compile_sqlite_utc_timestamp_default(element, compiler, **kwargs):
    return "(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"


@compiles(_UtcTimestampServerDefault, "postgresql")
def _compile_postgresql_utc_timestamp_default(element, compiler, **kwargs):
    return "(CURRENT_TIMESTAMP AT TIME ZONE 'UTC')"


class TimestampMixin:
    """Mixin that adds timestamp fields to models"""
    @declared_attr
    def created_at(cls):
        return Column(
            DateTime,
            default=utcnow_naive,
            server_default=_UtcTimestampServerDefault(),
            nullable=False,
        )
    
    @declared_attr
    def updated_at(cls):
        return Column(
            DateTime,
            default=utcnow_naive,
            onupdate=utcnow_naive,
            server_default=_UtcTimestampServerDefault(),
            nullable=False,
        )

# Ensure the writable data directory exists before SQLite connects.
from src.constants import DATA_DIR, AUTH_FILE, MEMORY_FILE, USER_PREFS_FILE, SETTINGS_FILE

# Explicit activation must own the persistence domain before this module's
# import-time migrations, or any later application import, can write to it.
# The normal legacy import contract remains unchanged when activation is off.
_hv2_activation_value = os.getenv("ODYSSEUS_HV2_ACTIVATE", "").strip().lower()
if _hv2_activation_value not in {"", "0", "false", "1", "true"}:
    raise ValueError("Invalid ODYSSEUS_HV2_ACTIVATE value")
_hv2_activation = _hv2_activation_value in {"1", "true"}
_hv2_native_http = os.getenv("ODYSSEUS_HV2_NATIVE_HTTP", "").strip().lower()
if _hv2_native_http not in {"", "0", "false", "1", "true"} or (
        _hv2_native_http in {"1", "true"} and not _hv2_activation):
    raise ValueError("Native HTTP serving requires explicit Harness V2 activation")
if not _hv2_activation:
    from src.host_docker_access import running_in_container
    Path(DATA_DIR).mkdir(parents=True, exist_ok=True)
    if not running_in_container():
        lock_private_folder(DATA_DIR)


def _default_database_url() -> str:
    return f"sqlite:///{Path(DATA_DIR) / 'app.db'}"


def _normalize_sqlite_url(url: str) -> str:
    """Resolve relative ordinary SQLite paths without rewriting URI filenames."""
    try:
        parsed = make_url(url)
    except Exception:
        return url

    if parsed.get_backend_name() != "sqlite":
        return url

    db_path = parsed.database
    if (
        not db_path
        or db_path == ":memory:"
        or str(db_path).lower().startswith("file:")
        or os.path.isabs(str(db_path))
    ):
        return url

    absolute_path = (Path(get_app_root()) / str(db_path)).resolve().as_posix()
    return parsed.set(database=absolute_path).render_as_string(
        hide_password=False
    )


def _normalize_database_url(url: str) -> str:
    """Keep bare PostgreSQL URLs on the driver shipped with the application."""
    # SQLAlchemy 2.1 changed its default to psycopg (version 3).
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url.removeprefix("postgresql://")
    return _normalize_sqlite_url(url)


# Get database URL from environment, default to SQLite in DATA_DIR
DATABASE_URL = _normalize_database_url(os.getenv("DATABASE_URL", _default_database_url()))

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30}
    if make_url(DATABASE_URL).get_backend_name() == "sqlite" else {},
)

hv2_bootstrap_ownership = None
if _hv2_activation:
    from src.agent_runtime.durability.contracts import Conflict
    from src.agent_runtime.durability.ownership import LocalDomainOwnership

    if (os.getenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "").lower() not in {"1", "true"}
            or os.getenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "").lower() not in {"1", "true"}
            or os.getenv("AUTH_ENABLED", "").lower() not in {"1", "true"}
            or os.getenv("LOCALHOST_BYPASS", "").lower() in {"1", "true"}
            or os.getenv("WEB_CONCURRENCY", "1") != "1"):
        raise Conflict("Harness V2 activation requires canonical, policy and authenticated single-worker configuration")
    if (engine.url.drivername not in ("sqlite", "sqlite+pysqlite") or engine.url.query
            or not engine.url.database or not Path(DATA_DIR).is_dir()):
        raise Conflict("Harness V2 activation requires an existing local SQLite data directory")
    _hv2_database_path = Path(engine.url.database)
    if not _hv2_database_path.is_absolute() or _hv2_database_path.parent != Path(DATA_DIR).absolute():
        raise Conflict("Harness V2 database must be in the configured data directory")
    try:
        hv2_bootstrap_ownership = LocalDomainOwnership.acquire(
            _hv2_database_path, _hv2_database_path.parent / "effects", enabled=True,
        )
    except BlockingIOError as error:
        raise Conflict("Harness V2 persistence domain is already held") from error


# Sidecar files SQLite can create next to the main DB. -journal is the default
# rollback journal; -wal/-shm appear once WAL is enabled. Each can hold copies of
# secret-bearing pages, so they get the same 0o600 lockdown as the DB itself.
_SQLITE_SIDECARS = ("-journal", "-wal", "-shm")


def _sqlite_db_path(url) -> Optional[str]:
    """Return the filesystem path for a file-backed SQLite URL.

    SQLite query parameters such as ``mode=memory`` only affect filename
    semantics when SQLAlchemy enables URI handling with ``uri=true``. Ordinary
    file URLs must therefore remain file-backed even when they contain a query
    parameter named ``mode``.

    For SQLite ``file:`` URIs, an empty authority or ``localhost`` identifies a
    local path. Other authorities are retained as UNC-style paths.
    """
    if url.get_backend_name() != "sqlite":
        return None

    db_path = url.database
    if not db_path or db_path == ":memory:":
        return None

    db_path = str(db_path)
    query = {
        str(key).lower(): str(value).strip().lower()
        for key, value in dict(getattr(url, "query", {}) or {}).items()
    }
    uri_enabled = query.get("uri") in {"1", "true", "yes", "on"}
    is_file_uri = db_path.lower().startswith("file:")

    if not uri_enabled or not is_file_uri:
        return db_path

    if (
        db_path.lower().startswith("file::memory:")
        or query.get("mode") == "memory"
    ):
        return None

    parsed = urlparse(db_path)
    fs_path = parsed.path or ""
    if not fs_path or fs_path == ":memory:":
        return None

    authority = parsed.netloc
    if authority and authority.lower() != "localhost":
        fs_path = f"//{authority}{fs_path}"

    return unquote(fs_path)

# Create session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


# Listening on the Engine class ensures this listener fires for all Engine
# instances created within the process, not just the primary application engine.
# The isinstance(sqlite3.Connection) check ensures that this PRAGMA foreign_keys=ON
# configuration remains a no-op when using non-SQLite database backends.
@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()


class EncryptedText(TypeDecorator):
    """Text column transparently encrypted at rest via src.secret_storage.

    Writes are Fernet-encrypted (`enc:` prefix); reads decrypt back to
    plaintext, so all consumers use the column normally. Legacy plaintext
    rows pass through unchanged until their next write (a startup migration
    encrypts them). Protects the SQLite file at rest (stolen backup / leaked
    image), not a live process that can read the key.
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        from src.secret_storage import encrypt
        return encrypt(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        from src.secret_storage import decrypt
        return decrypt(value)


class EncryptedJSON(TypeDecorator):
    """JSON dict column transparently encrypted at rest via src.secret_storage.

    Uses TEXT storage (SQLite and PostgreSQL compatible). Non-empty dicts are
    Fernet-encrypted with the `enc:` prefix; reads strictly decrypt and decode
    via `decrypt_json_strict` so wrong/missing keys or corrupted ciphertext
    raise `SecretDecryptionError` instead of silently discarding credentials.
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return "{}"
        if isinstance(value, str):
            from src.secret_storage import is_encrypted, decrypt_json_strict, encrypt_json
            if is_encrypted(value):
                return value
            parsed = decrypt_json_strict(value, context="sessions.headers")
            return encrypt_json(parsed)
        from src.secret_storage import encrypt_json
        return encrypt_json(value)

    def process_result_value(self, value, dialect):
        from src.secret_storage import decrypt_json_strict
        from core.session_header_migration import runtime_session_headers
        parsed = decrypt_json_strict(value, context="sessions.headers")
        return runtime_session_headers(parsed)


class Session(TimestampMixin, Base):
    """
    SQLAlchemy model for Session table.
    Represents a chat session with its configuration and metadata.
    """
    __tablename__ = "sessions"
    
    # Primary key
    id = Column(String, primary_key=True, index=True)
    # Existing rows retain NULL. Every new ORM-created row gets a distinct
    # identity even when a caller reuses the session ID and owner.
    incarnation = Column(String(32), default=lambda: uuid4().hex, nullable=True)
    
    # Session metadata
    name = Column(String, nullable=False)
    endpoint_url = Column(String, nullable=False)
    model = Column(String, nullable=False)
    owner = Column(String, nullable=True, index=True)  # username; null = legacy/shared
    
    # Configuration flags
    rag = Column(Boolean, default=False)
    archived = Column(Boolean, default=False)
    is_incognito = Column(Boolean, default=False, nullable=False, index=True)
    memory_extraction_enabled = Column(Boolean, default=True)
    memory_injection_enabled = Column(Boolean, default=True)
    skill_injection_enabled = Column(Boolean, default=True)
    thinking_mode = Column(String, nullable=True, default="off")
    temperature_override = Column(Float, nullable=True, default=None)
    max_tokens_override = Column(Integer, nullable=True, default=None)

    # Organization
    folder = Column(String, nullable=True, default=None)
    cwd = Column(String, nullable=True, default=None)
    # Registered ModelEndpoint this session is bound to. endpoint_url alone
    # cannot distinguish two endpoints that share a provider URL but use
    # different credentials (e.g. two ChatGPT Subscription accounts), so the
    # exact endpoint id is remembered here. NULL = legacy session; the first
    # deterministic, owner-scoped resolution persists a binding.
    endpoint_id = Column(String, nullable=True, index=True)
    
    # Headers encrypted at rest via EncryptedJSON (deferred so listing/cleanup
    # queries never decrypt or fail globally on a single unreadable row).
    headers = deferred(Column(EncryptedJSON, default=dict))
    # Recovery-only encrypted bytes share the session's ownership/deletion
    # lifecycle but are never included in normal header writes or reads.
    _headers_quarantine = deferred(Column("headers_quarantine", Text, nullable=True))
    
    # Timestamps are provided by TimestampMixin
    last_accessed = Column(DateTime, default=func.now(), onupdate=func.now())
    # Timestamp of the last actual MESSAGE in this session. Set explicitly
    # only when a message is persisted (NOT onupdate) — so it's a clean
    # "last conversation" signal, immune to renames / model swaps / merely
    # opening the chat (all of which bump updated_at and last_accessed).
    # The "Last active" sort uses this.
    last_message_at = Column(DateTime, nullable=True, default=None)
    # A chat started from a note (its agent runs): the one note this chat's
    # manage_notes may change. Set once, server-side, when the session is
    # created from that note; every later turn in the chat keeps it.
    note_scope_id = Column(String, nullable=True, default=None)
    # The checklist item a per-item run from that note is about, one line.
    # Set with note_scope_id at creation and put in the context of every
    # turn of the chat; a request never supplies it.
    note_focus_task = Column(Text, nullable=True, default=None)
    
    
    # Indexes - optimized composites
    __table_args__ = (
        Index('ix_sessions_active', 'archived', 'last_accessed'),
        Index('ix_sessions_search', 'name', 'archived'),
    )
    
    # Properties
    is_important = Column(Boolean, default=False)
    message_count = Column(Integer, default=0)
    total_input_tokens = Column(Integer, default=0)
    total_output_tokens = Column(Integer, default=0)
    total_cost_usd = Column(Float, default=0.0)
    mode = Column(String, nullable=True)  # 'agent', 'chat', or 'research'
    crew_member_id = Column(String, nullable=True)  # links to crew_members.id

    # Relationship to chat messages
    messages = relationship("ChatMessage", back_populates="session", cascade="all, delete-orphan")
    
    @property
    def is_active(self):
        """Check if session is active (not archived)"""
        return not self.archived
    
    def to_dict(self):
        """Convert session to dictionary for JSON serialization"""
        return {
            'id': self.id,
            'name': self.name,
            'model': self.model,
            'endpoint_url': self.endpoint_url,
            'rag': self.rag,
            'archived': self.archived,
            'is_incognito': bool(getattr(self, 'is_incognito', False)),
            'memory_extraction_enabled': self.memory_extraction_enabled is not False,
            'memory_injection_enabled': self.memory_injection_enabled is not False,
            'skill_injection_enabled': self.skill_injection_enabled is not False,
            'thinking_mode': self.thinking_mode or '',
            'temperature_override': self.temperature_override,
            'max_tokens_override': self.max_tokens_override,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
            'last_accessed': self.last_accessed.isoformat() if self.last_accessed else None,
            'last_message_at': self.last_message_at.isoformat() if self.last_message_at else None,
            'message_count': self.message_count,
            'is_important': self.is_important,
            'folder': self.folder,
            'total_input_tokens': self.total_input_tokens or 0,
            'total_output_tokens': self.total_output_tokens or 0,
            'total_cost_usd': self.total_cost_usd or 0.0,
            'crew_member_id': self.crew_member_id,
        }

class ChatMessage(Base):
    """
    SQLAlchemy model for ChatMessage table.
    Represents individual chat messages within a session.
    """
    __tablename__ = "chat_messages"
    
    # Primary key - using String to support UUIDs
    id = Column(String, primary_key=True, index=True)
    
    # Foreign key to Session
    session_id = Column(String, ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    
    # Message content
    role = Column(String, nullable=False)
    content = Column(Text, nullable=False)
    meta_data = Column("metadata", Text, nullable=True)  # JSON string for metrics etc.

    # Timestamp
    timestamp = Column(DateTime, default=utcnow_naive)
    
    # Relationship to Session
    session = relationship("Session", back_populates="messages")
    
    # Indexes - optimized composite
    __table_args__ = (
        Index('ix_messages_session_time', 'session_id', 'timestamp'),  # Composite for efficient message retrieval
    )

class BackgroundToolJob(Base):
    """Durable origin and once-only chat delivery for background tool work."""
    __tablename__ = "background_tool_jobs"
    id = Column(String, primary_key=True)
    session_id = Column(String, ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    owner = Column(String, nullable=False, index=True)
    tool = Column(String, nullable=False)
    query = Column(Text, nullable=False)
    rounds = Column(Integer, nullable=True)
    status = Column(String, nullable=False, default="running", index=True)
    payload = Column(Text, nullable=True)
    summary = Column(Text, nullable=True)
    message_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive)


class Document(TimestampMixin, Base):
    """Living document that the AI can create and edit in-place."""
    __tablename__ = "documents"

    id              = Column(String, primary_key=True, index=True)
    session_id      = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True, index=True)
    title           = Column(String, nullable=False, default="Untitled")
    language        = Column(String, nullable=True)          # "python", "markdown", "text", etc.
    current_content = Column(Text, nullable=False, default="")
    version_count   = Column(Integer, default=1)
    is_active       = Column(Boolean, default=True)
    # Soft-archive: hidden from the Library's Documents list/search/Tidy until
    # restored. Distinct from is_active (which tracks "open in a session").
    archived        = Column(Boolean, default=False)
    # Owner of this document. Documents used to derive ownership from their
    # linked chat session, but a session can be deleted (session_id → NULL via
    # SET NULL), orphaning the doc and making it vanish from the owner's
    # Library + search. Owning the row directly is robust against that.
    owner           = Column(String, nullable=True, index=True)
    tidy_verdict    = Column(String, nullable=True)        # "keep", "junk", or None (not yet reviewed)
    # Provenance: if this document was created by opening an email attachment,
    # these point back to the source email so the "Sign and reply" flow can
    # thread a response on the original conversation.
    source_email_uid         = Column(String, nullable=True)
    source_email_folder      = Column(String, nullable=True)
    source_email_account_id  = Column(String, nullable=True)
    source_email_message_id  = Column(String, nullable=True, index=True)

    session  = relationship("Session", backref=backref("documents", cascade="save-update, merge"))
    versions = relationship("DocumentVersion", back_populates="document",
                           cascade="all, delete-orphan", order_by="DocumentVersion.version_number")


class DocumentVersion(Base):
    """Immutable snapshot of a document at a point in time."""
    __tablename__ = "document_versions"

    id             = Column(String, primary_key=True, index=True)
    document_id    = Column(String, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    version_number = Column(Integer, nullable=False)
    content        = Column(Text, nullable=False)
    summary        = Column(String, nullable=True)     # Edit description
    source         = Column(String, default="ai")      # "ai" or "user"
    created_at     = Column(DateTime, default=utcnow_naive)

    document = relationship("Document", back_populates="versions")


class GalleryAlbum(TimestampMixin, Base):
    """A photo album/folder."""
    __tablename__ = "gallery_albums"

    id          = Column(String, primary_key=True, index=True)
    name        = Column(String, nullable=False)
    description = Column(Text, default="")
    cover_id    = Column(String, nullable=True)  # GalleryImage.id for cover photo
    owner       = Column(String, nullable=True, index=True)

    images = relationship("GalleryImage", back_populates="album")


class GalleryImage(TimestampMixin, Base):
    """Stores metadata for photos and AI-generated images."""
    __tablename__ = "gallery_images"

    id         = Column(String, primary_key=True, index=True)
    filename   = Column(String, nullable=False, unique=True)
    prompt     = Column(Text, nullable=False, default="")
    caption    = Column(Text, nullable=True, default="")
    model      = Column(String, nullable=True)
    size       = Column(String, nullable=True)
    quality    = Column(String, nullable=True)
    tags       = Column(String, nullable=True, default="")
    ai_tags    = Column(Text, nullable=True, default="")       # AI-generated tags (comma-separated)
    session_id = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True, index=True)
    album_id   = Column(String, ForeignKey("gallery_albums.id", ondelete="SET NULL"), nullable=True, index=True)
    owner      = Column(String, nullable=True, index=True)
    is_active  = Column(Boolean, default=True)
    favorite   = Column(Boolean, default=False)

    # File integrity
    file_hash  = Column(String(64), nullable=True, index=True)  # SHA-256

    # EXIF / photo metadata
    taken_at       = Column(DateTime, nullable=True, index=True)  # EXIF DateTimeOriginal
    camera_make    = Column(String, nullable=True)
    camera_model   = Column(String, nullable=True)
    gps_lat        = Column(String, nullable=True)  # stored as string for precision
    gps_lng        = Column(String, nullable=True)
    width          = Column(Integer, nullable=True)
    height         = Column(Integer, nullable=True)
    file_size      = Column(Integer, nullable=True)  # bytes

    session = relationship("Session", backref=backref("gallery_images"))
    album   = relationship("GalleryAlbum", back_populates="images")

    __table_args__ = (
        Index('ix_gallery_images_tags', 'tags'),
        Index('ix_gallery_images_model', 'model'),
        Index('ix_gallery_images_active', 'is_active', 'created_at'),
    )


class EmailAccount(TimestampMixin, Base):
    """A configured IMAP/SMTP account. Supports multiple accounts per user —
    exactly one row per owner has is_default=True.

    Security note: the passwords and OAuth tokens are EncryptedText, so every
    write through the model is encrypted via src/secret_storage.py. The key lives at data/.app_key (mode 0o600,
    gitignored). Anyone with read access to that file can decrypt every
    row, so the threat model is "stolen SQLite backup" rather than
    "process compromise". On first start any legacy plaintext rows are
    migrated automatically (see _migrate_encrypt_email_passwords).
    """
    __tablename__ = "email_accounts"

    id             = Column(String, primary_key=True, index=True)
    owner          = Column(String, nullable=True, index=True)
    name           = Column(String, nullable=False)  # Display name: "Work", "Personal", etc.
    is_default     = Column(Boolean, default=False, nullable=False)
    enabled        = Column(Boolean, default=True, nullable=False)

    # IMAP (receiving)
    imap_host      = Column(String, default="")
    imap_port      = Column(Integer, default=993)
    imap_user      = Column(String, default="")
    imap_password  = Column(EncryptedText, default="")
    imap_starttls  = Column(Boolean, default=True)

    # SMTP (sending)
    smtp_host      = Column(String, default="")
    smtp_port      = Column(Integer, default=465)
    smtp_security  = Column(String, default="ssl")  # ssl | starttls | none
    smtp_user      = Column(String, default="")
    smtp_password  = Column(EncryptedText, default="")

    from_address   = Column(String, default="")
    display_name   = Column(String, nullable=True)   # "Hriday Ranka" — used in From: header

    # OAuth2 (Google / Google Workspace).
    oauth_provider      = Column(String, nullable=True)   # "google" or None
    oauth_access_token  = Column(EncryptedText, nullable=True)
    oauth_refresh_token = Column(EncryptedText, nullable=True)
    oauth_token_expiry  = Column(String, nullable=True)   # unix timestamp string

    __table_args__ = (
        Index('ix_email_accounts_owner_default', 'owner', 'is_default'),
    )


class EmailAccountOwnerLock(Base):
    """Durable per-owner mutex for email-account default mutations.

    Row-locking databases serialize mutations by locking this row before they
    inspect or stage EmailAccount changes.  SQLite uses ``BEGIN IMMEDIATE``
    instead, because it ignores ``SELECT ... FOR UPDATE``; keeping the table in
    the shared metadata still makes the non-SQLite path available without a
    separate migration.  The empty key represents the normalized legacy /
    unconfigured scope shared by ``owner IS NULL`` and ``owner = ''`` rows.
    """
    __tablename__ = "email_account_owner_locks"

    owner_key = Column(String, primary_key=True)


class EmailLegacyMigrationState(Base):
    """Durable one-time legacy import/ownership assessment, without user data."""
    __tablename__ = "email_legacy_migration_state"
    name = Column(String, primary_key=True)


class EmailAccountOwnershipResolution(Base):
    """Ownership recovery receipt retained with the mailbox, never its credentials."""
    __tablename__ = "email_account_ownership_resolutions"
    account_id = Column(String, ForeignKey("email_accounts.id", ondelete="CASCADE"), primary_key=True)
    assigned_owner = Column(String, nullable=False)
    source = Column(String, nullable=False)
    resolved_at = Column(DateTime, nullable=False)


_EMAIL_ACCOUNT_DEFAULT_INDEX = "ux_email_accounts_one_default_per_owner"
_EMAIL_ACCOUNT_DEFAULT_INDEX_DDL = {
    "sqlite": (
        f"CREATE UNIQUE INDEX IF NOT EXISTS {_EMAIL_ACCOUNT_DEFAULT_INDEX} "
        "ON email_accounts (COALESCE(owner, '')) WHERE is_default = 1"
    ),
    "postgresql": (
        f"CREATE UNIQUE INDEX IF NOT EXISTS {_EMAIL_ACCOUNT_DEFAULT_INDEX} "
        "ON email_accounts ((COALESCE(owner, ''))) WHERE is_default IS TRUE"
    ),
}


# SQLAlchemy cannot express one portable partial, functional index across the
# two supported database families.  Register dialect-specific DDL so fresh
# databases get the invariant as part of create_all(); the startup migration
# below installs the same index on existing databases after normalizing legacy
# duplicate rows.
for _dialect_name, _index_ddl in _EMAIL_ACCOUNT_DEFAULT_INDEX_DDL.items():
    event.listen(
        EmailAccount.__table__,
        "after_create",
        DDL(_index_ddl).execute_if(dialect=_dialect_name),
    )


def lock_email_account_owner_mutations(db, *owners: str) -> None:
    """Lock normalized email-account owner scopes in canonical order.

    ``NULL`` and the empty string are one legacy/single-user owner partition,
    matching the unique default-account index.  SQLite has only a database
    writer reservation, while row-locking databases use durable mutex rows.
    Sorting all requested owner keys keeps multi-owner operations such as user
    rename from deadlocking with another mutation that requests the same keys
    in the opposite order.
    """
    from sqlalchemy.exc import IntegrityError

    owner_keys = sorted({owner or "" for owner in owners} or {""})
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
        return

    for owner_key in owner_keys:
        lock_row = db.get(
            EmailAccountOwnerLock,
            owner_key,
            with_for_update=True,
        )
        if lock_row is not None:
            continue

        inserted = False
        try:
            with db.begin_nested():
                db.add(EmailAccountOwnerLock(owner_key=owner_key))
                db.flush()
                inserted = True
        except IntegrityError:
            # A competing transaction created the mutex row first.  Once its
            # insert commits, lock that durable row before touching accounts.
            pass

        if not inserted:
            (
                db.query(EmailAccountOwnerLock)
                .filter(EmailAccountOwnerLock.owner_key == owner_key)
                .with_for_update()
                .one()
            )


class ModelEndpoint(TimestampMixin, Base):
    """Admin-configured model endpoints. Models are auto-discovered via /v1/models."""
    __tablename__ = "model_endpoints"

    id = Column(String, primary_key=True, index=True)
    name = Column(String, nullable=False)          # Display label, e.g. "Local vLLM", "OpenRouter"
    base_url = Column(String, nullable=False)      # Base URL, e.g. "http://localhost:8002/v1"
    api_key = Column(EncryptedText, nullable=True)  # Optional provider API key, encrypted at rest
    is_enabled = Column(Boolean, default=True)
    hidden_models = Column(Text, nullable=True)    # JSON list of model IDs that failed probing
    cached_models = Column(Text, nullable=True)    # JSON list of last-known model IDs (avoids probe on list)
    pinned_models = Column(Text, nullable=True)    # JSON list of admin-pinned model IDs (manual, may not appear in /v1/models)
    cookbook_serve_session_id = Column(String, nullable=True)  # Current Cookbook serve identity
    model_type = Column(String, nullable=True, default="llm")  # "llm" or "image"
    # auto = classify by URL; local = self-hosted server; api/proxy = external
    # OpenAI-compatible API even when reachable through a private/tailnet IP.
    endpoint_kind = Column(String, nullable=True, default="auto")
    # auto = background refresh with TTL/backoff; manual/disabled = cached-first
    # only unless an explicit endpoint probe is requested.
    model_refresh_mode = Column(String, nullable=True, default="auto")
    model_refresh_interval = Column(Integer, nullable=True, default=None)
    model_refresh_timeout = Column(Integer, nullable=True, default=None)
    # Whether models on this endpoint accept OpenAI-style function
    # schemas + emit `tool_calls`. Auto-detected at Cookbook auto-
    # register time from `--enable-auto-tool-choice` in the serve cmd;
    # can be toggled per-endpoint in the UI. NULL = unknown, falls
    # back to the model-name keyword heuristic in agent_loop.py.
    supports_tools = Column(Boolean, nullable=True, default=None)
    # JSON object: model id -> native tool schema surface preference.
    # Values: none, compact, full. Missing key = legacy automatic behavior.
    model_tool_modes = Column(Text, nullable=True)
    # Per-user ownership. NULL = legacy/shared (visible to every user) — this
    # is the historical default. When non-null, the model picker only shows
    # the endpoint to that user (admins always see everything).
    owner = Column(String, nullable=True, index=True)
    # Optional OAuth/session-backed credential row. Used by subscription-backed
    # providers that need refresh tokens instead of a static API key.
    provider_auth_id = Column(String, nullable=True, index=True)
    # Optional JSON config for image servers that do not speak the OpenAI
    # /images/generations protocol (custom path, method, field names, and
    # response shape). See src/custom_image_api.py.
    image_api = Column(Text, nullable=True)


class ProviderAuthSession(TimestampMixin, Base):
    """Encrypted OAuth/session credentials for refresh-aware model providers."""
    __tablename__ = "provider_auth_sessions"

    id = Column(String, primary_key=True, index=True)
    provider = Column(String, nullable=False, index=True)
    owner = Column(String, nullable=True, index=True)
    label = Column(String, nullable=True)
    base_url = Column(String, nullable=False)
    access_token = Column(EncryptedText, nullable=True)
    refresh_token = Column(EncryptedText, nullable=True)
    last_refresh = Column(DateTime, nullable=True)
    auth_mode = Column(String, nullable=True)

class McpServer(TimestampMixin, Base):
    """Admin-configured MCP (Model Context Protocol) tool servers."""
    __tablename__ = "mcp_servers"

    id = Column(String, primary_key=True, index=True)
    name = Column(String, nullable=False)
    transport = Column(String, nullable=False, default="stdio")  # "stdio" or "sse"
    command = Column(String, nullable=True)      # For stdio: executable path
    args = Column(Text, nullable=True)           # JSON array of command args
    env = Column(Text, nullable=True)            # JSON object of env vars
    url = Column(String, nullable=True)          # For SSE: server URL
    is_enabled = Column(Boolean, default=True)
    oauth_config = Column(Text, nullable=True)   # JSON: provider, keys_file, token_file, scopes
    disabled_tools = Column(Text, nullable=True)  # JSON array of tool names to hide from LLM
    trusted = Column(Boolean, default=False)      # Its reading tools run without asking
    oauth_tokens = Column(EncryptedText, nullable=True)  # JSON {tokens, client_info} for generic MCP OAuth, encrypted at rest


class Comparison(TimestampMixin, Base):
    """Stores A/B model comparison results."""
    __tablename__ = "comparisons"

    id = Column(String, primary_key=True, index=True)
    session_id = Column(String, nullable=True)     # Parent session context (optional)
    owner = Column(String, nullable=True, index=True)  # username
    prompt = Column(Text, nullable=False)
    model_a = Column(String, nullable=False)
    model_b = Column(String, nullable=False)
    endpoint_a = Column(String, nullable=False)
    endpoint_b = Column(String, nullable=False)
    response_a = Column(Text, nullable=True)
    response_b = Column(Text, nullable=True)
    metrics_a = Column(Text, nullable=True)         # JSON string
    metrics_b = Column(Text, nullable=True)         # JSON string
    winner = Column(String, nullable=True)           # "a", "b", "tie", or null
    is_blind = Column(Boolean, default=True)
    blind_mapping = Column(Text, nullable=True)      # JSON: {"left": "a"/"b", "right": "a"/"b"}
    voted_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index('ix_comparisons_voted_at', 'voted_at'),
    )


class Signature(TimestampMixin, Base):
    """User-saved visual signatures (image stamps).

    Reusable across PDF form filling, email composition, and document editing.
    `data_png` is a base64-encoded PNG (no `data:` prefix). The SVG vector
    column is reserved for future smooth vector storage. Both are stored
    Fernet-encrypted at rest (see EncryptedText / src.secret_storage); a
    handwritten signature is sensitive, so it must never sit plaintext in the
    DB file. Existing rows are migrated automatically on startup.
    """
    __tablename__ = "signatures"

    id = Column(String, primary_key=True, index=True)
    owner = Column(String, nullable=True, index=True)
    name = Column(String, nullable=False, default="Signature")
    data_png = Column(EncryptedText, nullable=False)   # base64 PNG, encrypted at rest
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    svg = Column(EncryptedText, nullable=True)         # vector signature, encrypted at rest


class ApiToken(TimestampMixin, Base):
    """API tokens for external integrations (n8n, Make, etc.)."""
    __tablename__ = "api_tokens"

    id = Column(String, primary_key=True, index=True)
    owner = Column(String, nullable=True, index=True)
    name = Column(String, nullable=False)
    token_hash = Column(String, nullable=False)
    token_prefix = Column(String, nullable=False)  # first 8 chars for display
    scopes = Column(String, nullable=False, default="chat")
    is_active = Column(Boolean, default=True)
    last_used_at = Column(DateTime, nullable=True)


class Webhook(TimestampMixin, Base):
    """Outgoing webhooks fired on events."""
    __tablename__ = "webhooks"

    id = Column(String, primary_key=True, index=True)
    name = Column(String, nullable=False)
    url = Column(String, nullable=False)
    secret = Column(String, nullable=True)  # HMAC-SHA256 signing secret
    events = Column(String, nullable=False)  # comma-separated event types
    is_active = Column(Boolean, default=True)
    last_triggered_at = Column(DateTime, nullable=True)
    last_status_code = Column(Integer, nullable=True)
    last_error = Column(String, nullable=True)


class UserTool(TimestampMixin, Base):
    """User-created sandboxed mini-apps/tools."""
    __tablename__ = "user_tools"

    id            = Column(String, primary_key=True, index=True)
    name          = Column(String, nullable=False)
    description   = Column(Text, nullable=True)
    icon          = Column(String, nullable=True, default="")
    html_content  = Column(Text, nullable=False)
    scope         = Column(String, nullable=False, default="global")  # "global" or session_id
    session_id    = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True)
    owner         = Column(String, nullable=True, index=True)      # username
    is_pinned     = Column(Boolean, default=False)
    is_active     = Column(Boolean, default=True)
    version       = Column(Integer, default=1)
    author        = Column(String, nullable=True, default="ai")

    session = relationship("Session", backref=backref("user_tools", cascade="all, delete-orphan"))

    __table_args__ = (
        Index('ix_user_tools_scope', 'scope'),
        Index('ix_user_tools_active', 'is_active'),
    )


class UserToolData(Base):
    """Key-value storage for user tool persistent data."""
    __tablename__ = "user_tool_data"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    tool_id    = Column(String, ForeignKey("user_tools.id", ondelete="CASCADE"), nullable=False)
    key        = Column(String, nullable=False)
    value      = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)

    tool = relationship("UserTool", backref=backref("data_entries", cascade="all, delete-orphan"))

    __table_args__ = (
        Index('ix_user_tool_data_tool_key', 'tool_id', 'key', unique=True),
    )


class CrewMember(TimestampMixin, Base):
    """A custom AI persona ('crew member') with its own personality, model, tools, and memory scope."""
    __tablename__ = "crew_members"

    id            = Column(String, primary_key=True, index=True)
    owner         = Column(String, nullable=True, index=True)
    name          = Column(String, nullable=False)
    avatar        = Column(String, nullable=True)
    user_name     = Column(String, nullable=True)          # what they call the user
    personality   = Column(Text, nullable=True)             # system prompt
    model         = Column(String, nullable=True)
    endpoint_url  = Column(String, nullable=True)
    greeting      = Column(Text, nullable=True)
    enabled_tools = Column(Text, nullable=True)             # JSON array or "all"
    session_id    = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True)
    is_active     = Column(Boolean, default=True)
    sort_order    = Column(Integer, default=0)
    is_default_assistant = Column(Boolean, default=False)   # singleton per-owner "personal assistant"
    timezone      = Column(String, nullable=True)           # IANA tz name (e.g. "America/New_York") for scheduled check-ins

    session = relationship("Session", foreign_keys=[session_id],
                           backref=backref("crew_member", uselist=False))


class ScheduledTask(TimestampMixin, Base):
    """A recurring or one-off task — LLM-powered or direct action, time or event triggered."""
    __tablename__ = "scheduled_tasks"

    id             = Column(String, primary_key=True, index=True)
    owner          = Column(String, nullable=True, index=True)
    name           = Column(String, nullable=False, default="Untitled Task")
    prompt         = Column(Text, nullable=True)              # LLM prompt (for task_type="llm")
    request_authority_json = Column(Text, nullable=True)       # server-only admitted request snapshot
    task_type      = Column(String, default="llm")            # "llm" | "action"
    action         = Column(String, nullable=True)            # builtin action name (for task_type="action")
    schedule       = Column(String, nullable=True)            # "once", "daily", "weekly", "monthly"
    scheduled_time = Column(String, nullable=True)            # "HH:MM" (24h, in timezone, or UTC without one)
    timezone       = Column(String, nullable=True)            # IANA zone of scheduled_time, scheduled_day and cron_expression
    scheduled_day  = Column(Integer, nullable=True)           # day-of-week 0=Mon for weekly, day-of-month for monthly
    scheduled_date = Column(DateTime, nullable=True)          # exact datetime for "once"
    trigger_type   = Column(String, default="schedule")       # "schedule" | "event"
    trigger_event  = Column(String, nullable=True)            # e.g. "session_created", "message_sent"
    trigger_count  = Column(Integer, nullable=True)           # fire every N events
    trigger_counter = Column(Integer, default=0)              # current count toward trigger_count
    next_run       = Column(DateTime, nullable=True, index=True)
    last_run       = Column(DateTime, nullable=True)
    status         = Column(String, default="active")         # "active", "paused", "completed"
    output_target  = Column(String, default="session")        # "session" (extensible later)
    session_id     = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True)
    model          = Column(String, nullable=True)
    endpoint_url   = Column(String, nullable=True)
    run_count      = Column(Integer, default=0)

    cron_expression = Column(String, nullable=True)           # cron string e.g. "*/5 * * * *"
    then_task_id   = Column(String, ForeignKey("scheduled_tasks.id", ondelete="SET NULL"), nullable=True)
    webhook_token  = Column(String, nullable=True, unique=True)
    crew_member_id = Column(String, nullable=True)     # optional link to crew_members.id
    # character_id historically referenced an agent_characters table that was
    # never actually created. Keep the column for schema compatibility but
    # drop the ForeignKey so SQLAlchemy table sort doesn't fail on flush.
    character_id   = Column(String, nullable=True)
    max_steps      = Column(Integer, nullable=True)       # max agent loop iterations (null=unlimited)
    email_results  = Column(Boolean, default=True)        # email results to character.email_to
    notifications_enabled = Column(Boolean, default=True) # per-task on/off for completion notifications

    session = relationship("Session", backref=backref("scheduled_tasks", cascade="save-update, merge"))
    then_task = relationship("ScheduledTask", remote_side=[id], foreign_keys=[then_task_id])

    __table_args__ = (
        Index('ix_scheduled_tasks_due', 'status', 'next_run'),
        Index('ix_scheduled_tasks_event', 'trigger_type', 'trigger_event', 'status'),
    )


class EditorDraft(TimestampMixin, Base):
    """Persisted in-progress gallery-editor session — layered project state
    that the user can close and reopen later. Stores the full layer payload
    as JSON (with base64-encoded PNG dataURLs per layer) plus a small
    thumbnail for the landing-screen list.
    """
    __tablename__ = "editor_drafts"

    id              = Column(String, primary_key=True, index=True)
    owner           = Column(String, nullable=True, index=True)
    name            = Column(String, nullable=False, default="Untitled")
    # If the draft was opened FROM a gallery photo, point back at it so we
    # can show "Resuming edit of <photo>" and so reopening that photo picks
    # up the same draft rather than starting fresh.
    source_image_id = Column(String, nullable=True, index=True)
    width           = Column(Integer, nullable=True)
    height          = Column(Integer, nullable=True)
    # Full draft body — layer pixels (base64 PNG dataURLs), offsets,
    # opacities, visibility, active id, next id, etc. Kept as TEXT/JSON so
    # we don't have to re-shape the model every time the editor adds a
    # new piece of state.
    payload         = Column(Text, nullable=False, default="")
    # Tiny preview (data URL, ~128px wide) for the landing list. Stored
    # inline so the list endpoint can return everything in one shot.
    thumbnail       = Column(Text, nullable=True)
    is_active       = Column(Boolean, default=True)

    __table_args__ = (
        Index('ix_editor_drafts_owner_updated', 'owner', 'is_active', 'updated_at'),
    )


class Project(TimestampMixin, Base):
    """Authoritative project representation."""
    __tablename__ = "projects"

    id = Column(String, primary_key=True, index=True)
    name = Column(String, nullable=False)
    owner = Column(String, nullable=False, index=True)
    revision = Column(Integer, default=1, nullable=False)


class ProjectMember(TimestampMixin, Base):
    """Membership in an authoritative project."""
    __tablename__ = "project_members"

    id = Column(String, primary_key=True)
    project_id = Column(String, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(String, nullable=False, index=True)
    role = Column(String, default="member", nullable=False)
    is_revoked = Column(Boolean, default=False, nullable=False)


class SessionProject(TimestampMixin, Base):
    """Authoritative association between a session and a project."""
    __tablename__ = "session_projects"

    session_id = Column(String, ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True)
    project_id = Column(String, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    assigned_by = Column(String, nullable=False)


class TaskRun(Base):
    """Record of a single execution of a ScheduledTask."""
    __tablename__ = "task_runs"

    id          = Column(String, primary_key=True, index=True)
    task_id     = Column(String, ForeignKey("scheduled_tasks.id", ondelete="CASCADE"), nullable=False)
    started_at  = Column(DateTime, nullable=False, default=utcnow_naive)
    finished_at = Column(DateTime, nullable=True)
    status      = Column(String, default="running")  # "running", "success", "error"
    result      = Column(Text, nullable=True)
    error       = Column(Text, nullable=True)
    tokens_used = Column(Integer, nullable=True)
    steps       = Column(Text, nullable=True)             # JSON log of agent tool calls
    model       = Column(String, nullable=True)           # model that actually ran (resolved at execution)

    task = relationship("ScheduledTask", backref=backref("runs", cascade="all, delete-orphan",
                        order_by="TaskRun.started_at.desc()"))

    __table_args__ = (
        Index('ix_task_runs_task', 'task_id', 'started_at'),
    )


class NotificationLog(Base):
    """Persisted task notifications, including completion and error text."""
    __tablename__ = "notification_logs"

    id         = Column(String, primary_key=True, index=True)
    owner      = Column(String, nullable=True, index=True)
    task_name  = Column(String, nullable=False)
    task_id    = Column(String, nullable=True, index=True)
    status     = Column(String, nullable=False, default="success")
    body       = Column(Text, nullable=True)
    timestamp  = Column(DateTime, nullable=False, default=utcnow_naive, index=True)

    __table_args__ = (
        Index('ix_notification_logs_owner_time', 'owner', 'timestamp'),
    )


class Memory(Base):
    """
    SQLAlchemy model for Memory table.
    Represents persistent memory entries with metadata.
    """
    __tablename__ = "memories"
    
    # Primary key
    id = Column(String, primary_key=True, index=True)
    
    # Memory content
    text = Column(Text, nullable=False)
    
    # Categorization
    category = Column(String, default='fact')
    source = Column(String, default='user')

    # Owner (username)
    owner = Column(String, nullable=True, index=True)

    # Reference to session (nullable)
    session_id = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True, index=True)

    # Timestamp as Unix timestamp
    timestamp = Column(Integer, default=lambda: int(utcnow_naive().timestamp()))

    # Relationship to Session
    session = relationship("Session", backref="memories")

    # Indexes - optimized composites
    __table_args__ = (
        Index('ix_memories_lookup', 'category', 'timestamp'),  # Composite for category-based queries
        Index('ix_memories_session', 'session_id', 'timestamp'),  # Composite for session-based queries
    )


def _migrate_add_last_message_at_column():
    """Add last_message_at to sessions + backfill from the latest message
    timestamp per session (fallback to last_accessed / created_at when a
    session has no messages). Idempotent: column-add is guarded, and the
    backfill only touches rows where last_message_at is still NULL so it
    won't clobber live values on later restarts."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            if "last_message_at" not in columns:
                timestamp_type = "DATETIME" if conn.dialect.name == "sqlite" else "TIMESTAMP"
                conn.exec_driver_sql(f"ALTER TABLE sessions ADD COLUMN last_message_at {timestamp_type}")
            # Backfill any NULL rows: newest message timestamp, else last_accessed,
            # else created_at. Only fills NULLs so it's safe on every startup.
            conn.exec_driver_sql(
                """
                UPDATE sessions
                   SET last_message_at = COALESCE(
                       (SELECT MAX(timestamp) FROM chat_messages
                         WHERE chat_messages.session_id = sessions.id),
                       last_accessed,
                       created_at
                   )
                 WHERE last_message_at IS NULL
                """
            )
            conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_sessions_last_message_at "
                "ON sessions(archived, last_message_at)"
            )
            logging.getLogger(__name__).info("Migrated: added + backfilled 'last_message_at' on sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"last_message_at migration failed: {e}")

def _migrate_add_memory_extraction_enabled_column():
    """Add per-session auto memory extraction toggle."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            if "memory_extraction_enabled" not in columns:
                conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN memory_extraction_enabled BOOLEAN DEFAULT TRUE")
                logging.getLogger(__name__).info("Migrated: added memory_extraction_enabled to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"memory_extraction_enabled migration failed: {e}")

def _migrate_add_skill_injection_enabled_column():
    """Add per-session skill injection toggle."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            if "skill_injection_enabled" not in columns:
                conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN skill_injection_enabled BOOLEAN DEFAULT TRUE")
                logging.getLogger(__name__).info("Migrated: added skill_injection_enabled to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"skill_injection_enabled migration failed: {e}")

def _migrate_add_memory_injection_enabled_column():
    """Add per-session memory context injection toggle."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            if "memory_injection_enabled" not in columns:
                conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN memory_injection_enabled BOOLEAN DEFAULT TRUE")
                logging.getLogger(__name__).info("Migrated: added memory_injection_enabled to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"memory_injection_enabled migration failed: {e}")

def _migrate_add_session_generation_settings_columns():
    """Add per-chat model generation controls."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            additions = {
                "thinking_mode": "VARCHAR DEFAULT 'off'",
                "temperature_override": "FLOAT",
                "max_tokens_override": "INTEGER",
                "note_scope_id": "VARCHAR",
                "note_focus_task": "TEXT",
            }
            for name, sql_type in additions.items():
                if name not in columns:
                    conn.exec_driver_sql(f"ALTER TABLE sessions ADD COLUMN {name} {sql_type}")
    except Exception as e:
        logging.getLogger(__name__).warning(f"session generation settings migration failed: {e}")

def _migrate_add_document_archived_column():
    """Add `archived` to documents (soft-archive flag). Guarded + idempotent."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "documents")
            if "archived" not in columns:
                conn.exec_driver_sql("ALTER TABLE documents ADD COLUMN archived BOOLEAN DEFAULT FALSE")
                logging.getLogger(__name__).info("Migrated: added 'archived' to documents")
    except Exception as e:
        logging.getLogger(__name__).warning(f"documents.archived migration failed: {e}")

def _migrate_add_owner_column():
    """Add owner column to sessions table if it doesn't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            if "owner" not in columns:
                conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN owner TEXT")
                conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_sessions_owner ON sessions(owner)")
                logging.getLogger(__name__).info("Migrated: added 'owner' column to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration check failed: {e}")

def _migrate_model_endpoints():
    """Recreate the pre-base_url model_endpoints table on legacy SQLite files."""
    db_path = _sqlite_db_path(make_url(DATABASE_URL))
    if db_path is None or not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(model_endpoints)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "base_url" not in columns:
            conn.execute("DROP TABLE IF EXISTS model_endpoints")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: dropped old model_endpoints table (schema change)")
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_endpoints migration check failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_hidden_models_column():
    """Add hidden_models column to model_endpoints if it doesn't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "model_endpoints")
            if columns and "hidden_models" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN hidden_models TEXT")
                logging.getLogger(__name__).info("Migrated: added 'hidden_models' column to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"hidden_models migration failed: {e}")

def _migrate_add_model_endpoint_owner_column():
    """Add owner column to model_endpoints if it doesn't exist.

    Without this column, the per-user model picker query
    `(owner == user) | (owner IS NULL)` fails with `OperationalError:
    no such column: model_endpoints.owner`, leaving non-admin users
    with an empty picker even when `allowed_models` is unrestricted.
    Backfills NULL for existing rows (treated as shared by the filter).
    """
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "model_endpoints")
            if columns and "owner" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN owner VARCHAR")
                conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_model_endpoints_owner ON model_endpoints(owner)")
                logging.getLogger(__name__).info("Migrated: added 'owner' column + index to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_endpoints.owner migration failed: {e}")

def _migrate_add_provider_auth_id_column():
    """Add provider_auth_id column to model_endpoints if it doesn't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "model_endpoints")
            if columns and "provider_auth_id" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN provider_auth_id VARCHAR")
                conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_model_endpoints_provider_auth_id ON model_endpoints(provider_auth_id)")
                logging.getLogger(__name__).info("Migrated: added 'provider_auth_id' column + index to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_endpoints.provider_auth_id migration failed: {e}")

def _migrate_add_note_calendar_event_uid_column():
    """Add calendar_event_uid column to notes if it doesn't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(notes)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "calendar_event_uid" not in columns:
            conn.execute("ALTER TABLE notes ADD COLUMN calendar_event_uid VARCHAR")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_notes_calendar_event_uid ON notes(calendar_event_uid)")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'calendar_event_uid' column + index to notes")
    except Exception as e:
        logging.getLogger(__name__).warning(f"notes.calendar_event_uid migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_model_type_column():
    """Add model_type column to model_endpoints if it doesn't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "model_endpoints")
            if columns and "model_type" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN model_type TEXT DEFAULT 'llm'")
                logging.getLogger(__name__).info("Migrated: added 'model_type' column to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_type migration failed: {e}")

def _migrate_add_model_endpoint_refresh_columns():
    """Add endpoint classification / refresh policy columns if missing."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "model_endpoints")
            if columns and "endpoint_kind" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN endpoint_kind TEXT DEFAULT 'auto'")
            if columns and "model_refresh_mode" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN model_refresh_mode TEXT DEFAULT 'auto'")
            if columns and "model_refresh_interval" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN model_refresh_interval INTEGER")
            if columns and "model_refresh_timeout" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN model_refresh_timeout INTEGER")
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_endpoints refresh-policy migration failed: {e}")

def _migrate_add_model_endpoint_image_api_column():
    """Add the image_api JSON column for non-OpenAI image servers."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(model_endpoints)").fetchall()]
        if columns and "image_api" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN image_api TEXT")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'image_api' column to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"image_api migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_task_run_model_column():
    """Add model column to task_runs if it doesn't exist (records which model ran)."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "task_runs")
            if columns and "model" not in columns:
                conn.exec_driver_sql("ALTER TABLE task_runs ADD COLUMN model TEXT")
                logging.getLogger(__name__).info("Migrated: added 'model' column to task_runs")
    except Exception as e:
        logging.getLogger(__name__).warning(f"task_runs model migration failed: {e}")

def _migrate_add_supports_tools_column():
    """Add supports_tools column to model_endpoints if it doesn't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "model_endpoints")
            if columns and "supports_tools" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN supports_tools BOOLEAN")
                logging.getLogger(__name__).info("Migrated: added 'supports_tools' column to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"supports_tools migration failed: {e}")

def _migrate_add_model_tool_modes_column():
    """Add per-model tool-surface preferences to model_endpoints if missing."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "model_endpoints")
            if columns and "model_tool_modes" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN model_tool_modes TEXT")
                logging.getLogger(__name__).info("Migrated: added 'model_tool_modes' column to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_tool_modes migration failed: {e}")

def _migrate_add_cached_models_column():
    """Add cached_models column to model_endpoints if it doesn't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "model_endpoints")
            if columns and "cached_models" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN cached_models TEXT")
    except Exception as e:
        logging.getLogger(__name__).warning(f"cached_models migration failed: {e}")

def _migrate_add_pinned_models_column():
    """Add pinned_models column to model_endpoints if it doesn't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "model_endpoints")
            if columns and "pinned_models" not in columns:
                conn.exec_driver_sql("ALTER TABLE model_endpoints ADD COLUMN pinned_models TEXT")
                logging.getLogger(__name__).info("Migrated: added 'pinned_models' column to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"pinned_models migration failed: {e}")

def _migrate_add_cookbook_serve_session_id_column():
    """Bind Cookbook cleanup to the serve session that owns the endpoint."""
    from sqlalchemy import inspect

    with engine.begin() as conn:
        columns = {
            column["name"]
            for column in inspect(conn).get_columns("model_endpoints")
        }

        if "cookbook_serve_session_id" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE model_endpoints "
                    "ADD COLUMN cookbook_serve_session_id VARCHAR"
                )
            )


def _migrate_add_notes_sort_order():
    """Add sort_order, image_url, repeat columns to notes if they don't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "notes")
            if columns and "sort_order" not in columns:
                conn.exec_driver_sql("ALTER TABLE notes ADD COLUMN sort_order INTEGER DEFAULT 0")
            if columns and "image_url" not in columns:
                conn.exec_driver_sql("ALTER TABLE notes ADD COLUMN image_url TEXT")
            if columns and "repeat" not in columns:
                conn.exec_driver_sql("ALTER TABLE notes ADD COLUMN repeat TEXT DEFAULT 'none'")
            if columns and "ai_classification" not in columns:
                conn.exec_driver_sql("ALTER TABLE notes ADD COLUMN ai_classification TEXT")
            if columns and "ai_content_hash" not in columns:
                conn.exec_driver_sql("ALTER TABLE notes ADD COLUMN ai_content_hash TEXT")
            if columns and "agent_session_id" not in columns:
                conn.exec_driver_sql("ALTER TABLE notes ADD COLUMN agent_session_id TEXT")
            if columns and "agent_undo" not in columns:
                conn.exec_driver_sql("ALTER TABLE notes ADD COLUMN agent_undo TEXT")
    except Exception as e:
        logging.getLogger(__name__).warning(f"notes migration failed: {e}")


# Original values of every note the markdown-content migrations rewrote. A row
# is written once, before that note is first changed, and never overwritten, so
# it always holds the pre-migration state. Rolling back is plain SQL:
#
#   UPDATE notes SET
#     content   = (SELECT content   FROM note_legacy_fields WHERE note_id = notes.id),
#     items     = (SELECT items     FROM note_legacy_fields WHERE note_id = notes.id),
#     image_url = (SELECT image_url FROM note_legacy_fields WHERE note_id = notes.id),
#     note_type = (SELECT note_type FROM note_legacy_fields WHERE note_id = notes.id)
#   WHERE id IN (SELECT note_id FROM note_legacy_fields);
#   DELETE FROM note_legacy_fields;
#   DROP TRIGGER IF EXISTS note_legacy_fields_follow_note_delete;
#
# That restores the columns as they were at migration time; edits made to
# those notes afterwards are lost, so it is a rollback, not a merge.
NOTE_LEGACY_FIELDS_DDL = (
    "CREATE TABLE IF NOT EXISTS note_legacy_fields ("
    "note_id TEXT PRIMARY KEY, content TEXT, items TEXT, image_url TEXT, "
    "note_type TEXT, migrated_at TEXT NOT NULL)"
)


# A backup row is only useful while its note exists. Every delete path (the
# route, the agent tool, calendar deletes, the CLI, the admin wipe, account
# deletion) goes through the `notes` table, so one trigger removes the row
# with its note instead of each path having to remember it.
NOTE_LEGACY_FIELDS_TRIGGER = "note_legacy_fields_follow_note_delete"
NOTE_LEGACY_FIELDS_TRIGGER_DDL = (
    f"CREATE TRIGGER IF NOT EXISTS {NOTE_LEGACY_FIELDS_TRIGGER} AFTER DELETE ON notes "
    "BEGIN DELETE FROM note_legacy_fields WHERE note_id = OLD.id; END"
)

def _note_migration_db_path() -> Optional[str]:
    """The SQLite file the note migrations open, or None.

    Resolved through `_sqlite_db_path`, so a driver-qualified URL such as
    `sqlite+pysqlite:///...` migrates like `sqlite:///...`. None for another
    backend, an in-memory database, or a file that does not exist yet.
    """
    try:
        path = _sqlite_db_path(make_url(DATABASE_URL))
    except Exception:
        return None
    if not path or not os.path.exists(path):
        return None
    return path


def _backup_note_legacy_fields(conn, note_id, content, items, image_url, note_type):
    conn.execute(
        "INSERT OR IGNORE INTO note_legacy_fields "
        "(note_id, content, items, image_url, note_type, migrated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (note_id, content, items, image_url, note_type, datetime.now(timezone.utc).isoformat()),
    )


def _migrate_unify_notes():
    """Fold the legacy `items` checklist into markdown task lines in `content`.

    A note is one markdown document now; the API derives `items` from the task
    lines. Every row that still has a non-empty `items` array gets the items
    appended to its content (see `merge_items_into_content`), then `items` is
    cleared. The original columns go to `note_legacy_fields` first, in the same
    transaction as the rewrite.

    Each row commits or rolls back on its own: one malformed legacy row is
    skipped, keeps its `items` for the next boot, and does not stop the rows
    after it. Idempotent: a converted row has `items` NULL and is not selected
    again.
    """
    import sqlite3
    from core.notes_markdown import load_legacy_items, merge_items_into_content
    db_path = _note_migration_db_path()
    if not db_path:
        return
    log = logging.getLogger(__name__)
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.isolation_level = None
        columns = [row[1] for row in conn.execute("PRAGMA table_info(notes)").fetchall()]
        if not columns or "items" not in columns:
            return
        conn.execute(NOTE_LEGACY_FIELDS_DDL)
        candidate_ids = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM notes "
                "WHERE items IS NOT NULL AND items != '' AND items != '[]'"
            ).fetchall()
        ]
        converted = skipped = 0
        for note_id in candidate_ids:
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT id, content, items, image_url, note_type FROM notes "
                        "WHERE id = ? AND items IS NOT NULL AND items != '' AND items != '[]'",
                        (note_id,),
                    ).fetchone()
                    if not row:
                        conn.execute("COMMIT")
                        continue
                    _, content, items_raw, image_url, note_type = row
                    items = load_legacy_items(items_raw)
                    if items is None:
                        raise ValueError("items is not a JSON array")
                    new_content = merge_items_into_content(content, items)
                    _backup_note_legacy_fields(conn, note_id, content, items_raw, image_url, note_type)
                    conn.execute(
                        "UPDATE notes SET content = ?, items = NULL WHERE id = ?",
                        (new_content, note_id),
                    )
                    conn.execute("COMMIT")
                    converted += 1
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            except Exception as row_err:
                skipped += 1
                log.warning(f"notes unify migration: skipped note {note_id}: {row_err}")
        if skipped:
            log.warning(f"notes unify migration: {skipped} note(s) kept their items for a retry")
        if converted:
            log.info(f"Migrated: folded checklist items into content for {converted} note(s)")
    except Exception as e:
        log.warning(f"notes unify migration skipped: {e}")
    finally:
        if conn is not None:
            conn.close()


def _migrate_fold_image_url():
    """Move the legacy single `image_url` into content as `![](image_url)`.

    Keep the column as the identity of the legacy attachment for old writers.
    Skip content that already references the URL. `gallery_id` is left alone.
    Same backup, per-row isolation and idempotency as
    `_migrate_unify_notes`.
    """
    import sqlite3
    from core.notes_markdown import fold_image_url
    db_path = _note_migration_db_path()
    if not db_path:
        return
    log = logging.getLogger(__name__)
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.isolation_level = None
        columns = [row[1] for row in conn.execute("PRAGMA table_info(notes)").fetchall()]
        if not columns or "image_url" not in columns:
            return
        conn.execute(NOTE_LEGACY_FIELDS_DDL)
        candidate_ids = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM notes "
                "WHERE image_url IS NOT NULL AND TRIM(image_url) != ''"
            ).fetchall()
        ]
        converted = skipped = 0
        for note_id in candidate_ids:
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT id, content, items, image_url, note_type FROM notes "
                        "WHERE id = ? AND image_url IS NOT NULL AND TRIM(image_url) != ''",
                        (note_id,),
                    ).fetchone()
                    if not row:
                        conn.execute("COMMIT")
                        continue
                    _, content, items_raw, image_url, note_type = row
                    new_content = fold_image_url(content, image_url)
                    if new_content == content:
                        conn.execute("COMMIT")
                        continue
                    _backup_note_legacy_fields(conn, note_id, content, items_raw, image_url, note_type)
                    conn.execute(
                        "UPDATE notes SET content = ? WHERE id = ?",
                        (new_content, note_id),
                    )
                    conn.execute("COMMIT")
                    converted += 1
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            except Exception as row_err:
                skipped += 1
                log.warning(f"notes image migration: skipped note {note_id}: {row_err}")
        if converted:
            log.info(f"Migrated: moved image_url into content for {converted} note(s)")
    except Exception as e:
        log.warning(f"notes image migration skipped: {e}")
    finally:
        if conn is not None:
            conn.close()


def _migrate_note_legacy_fields_cleanup():
    """Tie `note_legacy_fields` rows to their note's lifetime.

    Installs `NOTE_LEGACY_FIELDS_TRIGGER` once the backup table exists and
    drops the rows whose note was deleted before the trigger was there.
    Idempotent; a database without the backup table is left alone.
    """
    import sqlite3
    db_path = _note_migration_db_path()
    if not db_path:
        return
    log = logging.getLogger(__name__)
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "note_legacy_fields" not in tables or "notes" not in tables:
            return
        with conn:
            conn.execute(NOTE_LEGACY_FIELDS_TRIGGER_DDL)
            dropped = conn.execute(
                "DELETE FROM note_legacy_fields WHERE note_id NOT IN (SELECT id FROM notes)"
            ).rowcount
        if dropped:
            log.info(f"Cleaned up: dropped {dropped} note_legacy_fields row(s) of deleted notes")
    except Exception as e:
        log.warning(f"note_legacy_fields cleanup skipped: {e}")
    finally:
        if conn is not None:
            conn.close()


def _migrate_note_shares_cascade():
    """Rebuild a `note_shares` table that predates the `ON DELETE CASCADE`.

    Test builds of an earlier sharing design created `note_shares` with a
    plain `REFERENCES notes (id)` and a differently named unique index.
    `create_all` skips an existing table, so on those DBs deleting a shared
    note raised an IntegrityError. When the foreign key lacks the cascade,
    the table is recreated from the current model (columns, FK, indexes) and
    its rows copied, in one transaction. A table that already cascades is
    left alone.

    The copy is defensive about what those builds may have left: a missing
    `id`, timestamp or `permission` column, or a NULL in one, gets a default
    (`view` for the permission, the least access); an unknown permission
    becomes `view`; usernames are trimmed and lowercased; duplicate grants
    for one account collapse into one, keeping `edit` over `view`. Only rows
    that cannot be kept (no note, no username, a duplicate) are dropped, and
    each reason is counted in the log. `PRAGMA foreign_key_check` runs before
    the commit, so a rebuild that would leave a dangling row rolls back.
    """
    import sqlite3
    from sqlalchemy.dialects import sqlite as sqlite_dialect
    from sqlalchemy.schema import CreateIndex, CreateTable
    db_path = _note_migration_db_path()
    if not db_path:
        return
    log = logging.getLogger(__name__)
    conn = None
    try:
        conn = sqlite3.connect(db_path, isolation_level=None)
        fks = conn.execute("PRAGMA foreign_key_list(note_shares)").fetchall()
        # (id, seq, table, from, to, on_update, on_delete, match)
        note_fk = [fk for fk in fks if fk[2] == "notes" and fk[3] == "note_id"]
        if not note_fk or all(fk[6].upper() == "CASCADE" for fk in note_fk):
            return
        table = NoteShare.__table__
        dialect = sqlite_dialect.dialect()
        create_sql = str(CreateTable(table).compile(dialect=dialect)).strip()
        if not create_sql.startswith("CREATE TABLE note_shares ("):
            raise RuntimeError("unexpected note_shares DDL")
        create_sql = create_sql.replace("CREATE TABLE note_shares (", "CREATE TABLE note_shares_new (", 1)
        index_sqls = [str(CreateIndex(ix).compile(dialect=dialect)) for ix in table.indexes]
        old_cols = {row[1] for row in conn.execute("PRAGMA table_info(note_shares)").fetchall()}
        if not {"note_id", "shared_with"} <= old_cols:
            raise RuntimeError("note_shares has no note_id/shared_with columns")
        now = "strftime('%Y-%m-%d %H:%M:%f', 'now')"
        source = {
            "id": "COALESCE(NULLIF(TRIM(id), ''), lower(hex(randomblob(16))))" if "id" in old_cols else "lower(hex(randomblob(16)))",
            "note_id": "note_id",
            "shared_with": "lower(trim(shared_with))",
            "permission": (
                "CASE WHEN lower(trim(permission)) IN ('view', 'edit') THEN lower(trim(permission)) ELSE 'view' END"
                if "permission" in old_cols else "'view'"
            ),
            "created_at": f"COALESCE(created_at, {now})" if "created_at" in old_cols else now,
            "updated_at": (
                f"COALESCE(updated_at, created_at, {now})" if "updated_at" in old_cols and "created_at" in old_cols
                else f"COALESCE(updated_at, {now})" if "updated_at" in old_cols
                else f"COALESCE(created_at, {now})" if "created_at" in old_cols
                else now
            ),
        }
        cols = [c.name for c in table.columns]
        missing = [c for c in cols if c not in source]
        if missing:
            raise RuntimeError(f"no copy rule for note_shares column(s) {missing}")
        ordered = ", ".join(f"{source[c]} AS {c}" for c in cols)
        rank_order = "CASE permission WHEN 'edit' THEN 0 ELSE 1 END, created_at, id"
        copy_sql = (
            f"INSERT INTO note_shares_new ({', '.join(cols)}) "
            f"SELECT {', '.join(cols)} FROM ("
            f"  SELECT *, ROW_NUMBER() OVER (PARTITION BY note_id, shared_with ORDER BY {rank_order}) AS rn"
            f"  FROM (SELECT {ordered} FROM note_shares"
            f"        WHERE note_id IN (SELECT id FROM notes) AND trim(COALESCE(shared_with, '')) != '')"
            f") WHERE rn = 1"
        )
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN")
        try:
            total = conn.execute("SELECT COUNT(*) FROM note_shares").fetchone()[0]
            orphans = conn.execute(
                "SELECT COUNT(*) FROM note_shares WHERE note_id IS NULL OR note_id NOT IN (SELECT id FROM notes)"
            ).fetchone()[0]
            no_user = conn.execute(
                "SELECT COUNT(*) FROM note_shares WHERE note_id IN (SELECT id FROM notes) "
                "AND trim(COALESCE(shared_with, '')) = ''"
            ).fetchone()[0]
            conn.execute("DROP TABLE IF EXISTS note_shares_new")
            conn.execute(create_sql)
            conn.execute(copy_sql)
            copied = conn.execute("SELECT COUNT(*) FROM note_shares_new").fetchone()[0]
            conn.execute("DROP TABLE note_shares")
            conn.execute("ALTER TABLE note_shares_new RENAME TO note_shares")
            for sql in index_sqls:
                conn.execute(sql)
            dangling = conn.execute("PRAGMA foreign_key_check(note_shares)").fetchall()
            if dangling:
                raise RuntimeError(f"{len(dangling)} note_shares row(s) would point at a missing note")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        duplicates = total - orphans - no_user - copied
        dropped = total - copied
        detail = f"{copied} row(s) kept, {dropped} dropped"
        if dropped:
            detail += f": {orphans} without a note, {no_user} without a username, {duplicates} duplicate(s)"
        log.info(f"Migrated: rebuilt note_shares with ON DELETE CASCADE ({detail})")
        if dropped:
            log.warning(f"note_shares cascade migration dropped {dropped} row(s) ({detail})")
    except Exception as e:
        log.warning(f"note_shares cascade migration skipped: {e}")
    finally:
        if conn is not None:
            try:
                conn.execute("PRAGMA foreign_keys=ON")
            except Exception:
                pass
            conn.close()


def _migrate_add_mode_column():
    """Add mode column to sessions table if it doesn't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            if "mode" not in columns:
                conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN mode TEXT")
                logging.getLogger(__name__).info("Migrated: added 'mode' column to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration check for mode failed: {e}")

def _migrate_add_folder_column():
    """Add folder column to sessions table if it doesn't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            if "folder" not in columns:
                conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN folder TEXT")
                logging.getLogger(__name__).info("Migrated: added 'folder' column to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration check for folder failed: {e}")

def _migrate_add_session_cwd_column():
    """Add cwd column to sessions table if it doesn't exist."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            if "cwd" not in columns:
                conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN cwd TEXT")
                logging.getLogger(__name__).info("Migrated: added 'cwd' column to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration check for cwd failed: {e}")

def _migrate_add_session_is_incognito_column(target_engine=None):
    """Add explicit `is_incognito` metadata column + index on sessions (SQLite & PostgreSQL).

    NEVER infers incognito state from historical session display names (`Nobody`
    or `Incognito`); all pre-existing sessions safely default to False.
    """
    eff_engine = target_engine if target_engine is not None else engine
    with eff_engine.begin() as connection:
        schema = inspect(connection)
        if not schema.has_table("sessions"):
            return
        columns = {column["name"] for column in schema.get_columns("sessions")}
        if "is_incognito" not in columns:
            if connection.dialect.name == "postgresql":
                connection.execute(
                    text("ALTER TABLE sessions ADD COLUMN is_incognito BOOLEAN NOT NULL DEFAULT FALSE")
                )
            else:
                connection.execute(
                    text("ALTER TABLE sessions ADD COLUMN is_incognito BOOLEAN NOT NULL DEFAULT 0")
                )
            logger.info("Migrated: added 'is_incognito' column to sessions")
        index = next(
            (idx for idx in Session.__table__.indexes if idx.name == "ix_sessions_is_incognito"),
            None,
        )
        if index is not None:
            index.create(bind=connection, checkfirst=True)


def _migrate_add_session_endpoint_id_column():
    """Add the nullable binding and index without rewriting existing sessions."""
    with engine.begin() as connection:
        schema = inspect(connection)
        if not schema.has_table("sessions"):
            return
        columns = {column["name"] for column in schema.get_columns("sessions")}
        if "endpoint_id" not in columns:
            connection.execute(text("ALTER TABLE sessions ADD COLUMN endpoint_id VARCHAR"))
        index = next(index for index in Session.__table__.indexes if index.name == "ix_sessions_endpoint_id")
        index.create(bind=connection, checkfirst=True)


def _migrate_add_token_columns():
    """Add cumulative token tracking columns to sessions table."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            for column in ("total_input_tokens", "total_output_tokens"):
                if column not in columns:
                    conn.exec_driver_sql(f"ALTER TABLE sessions ADD COLUMN {column} INTEGER DEFAULT 0")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration check for token columns failed: {e}")

def _migrate_add_total_cost_usd():
    """Add cumulative USD cost column to sessions table."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "sessions")
            if "total_cost_usd" not in columns:
                conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN total_cost_usd REAL DEFAULT 0.0")
                logging.getLogger(__name__).info("Migrated: added total_cost_usd column to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration check for total_cost_usd failed: {e}")

def _migrate_add_owner_to_table(table_name: str, index_name: str):
    """Generic helper: add owner TEXT column + index to a table if missing."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, table_name)
            if "owner" not in columns:
                conn.exec_driver_sql(f"ALTER TABLE {table_name} ADD COLUMN owner TEXT")
                conn.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS {index_name} ON {table_name}(owner)")
                logging.getLogger(__name__).info(f"Migrated: added 'owner' column to {table_name}")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration owner column for {table_name} failed: {e}")

def _migrate_add_multiuser_owner_columns():
    """Add owner column to memories, gallery_images, user_tools, comparisons."""
    _migrate_add_owner_to_table("memories", "ix_memories_owner")
    _migrate_add_owner_to_table("gallery_images", "ix_gallery_images_owner")
    _migrate_add_owner_to_table("user_tools", "ix_user_tools_owner")
    _migrate_add_owner_to_table("comparisons", "ix_comparisons_owner")
    _migrate_add_owner_to_table("api_tokens", "ix_api_tokens_owner")
    # documents derived ownership from their session join until this column
    # existed; the legacy-owner sweep (below) backfills it on the next boot.
    _migrate_add_owner_to_table("documents", "ix_documents_owner")


def _migrate_add_gallery_caption_column():
    """Add OCR/vision caption storage for gallery images."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "gallery_images")
            if columns and "caption" not in columns:
                conn.exec_driver_sql("ALTER TABLE gallery_images ADD COLUMN caption TEXT DEFAULT ''")
                logging.getLogger(__name__).info("Migrated: added caption column to gallery_images")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration gallery caption column failed: {e}")

def _migrate_add_api_token_scopes_column():
    """Add API token scopes for existing installs.

    Existing tokens get the current only-supported scope (`chat`) so they keep
    working after the schema migration, but route checks no longer treat tokens
    as an unscoped bearer credential.
    """
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "api_tokens")
            if columns and "scopes" not in columns:
                conn.exec_driver_sql("ALTER TABLE api_tokens ADD COLUMN scopes TEXT NOT NULL DEFAULT 'chat'")
                conn.exec_driver_sql("UPDATE api_tokens SET scopes = 'chat' WHERE scopes IS NULL OR scopes = ''")
                logging.getLogger(__name__).info("Migrated: added scopes column to api_tokens")
    except Exception as e:
        logging.getLogger(__name__).warning(f"api_tokens.scopes migration failed: {e}")

def _migrate_assign_legacy_owner():
    """Assign all null-owner data to the first (admin) user.

    Runs at boot AND periodically (sweep_null_owners) so that data created
    while auth is disabled / middleware is bypassed via localhost doesn't
    sit in the DB as world-visible. Previously only swept 5 tables; the
    actual set of owner-bearing tables is much larger.
    """
    import json as _json

    db_path = _sqlite_db_path(make_url(DATABASE_URL))
    if db_path is None or not os.path.exists(db_path):
        return

    # Find admin user from auth.json. The auth schema uses `is_admin: True`,
    # not `role: "admin"` — old code looked for the wrong field and silently
    # fell through to "first user" every time.
    auth_path = os.path.join(os.path.dirname(db_path), "auth.json")
    if not os.path.isabs(auth_path):
        auth_path = AUTH_FILE
    admin_user = None
    try:
        with open(auth_path, "r", encoding="utf-8") as f:
            auth_data = _json.load(f)
        users = auth_data.get("users", {})
        if users:
            for uname, udata in users.items():
                if udata.get("is_admin") is True:
                    admin_user = uname
                    break
            if not admin_user:
                admin_user = next(iter(users))
    except Exception:
        pass

    if not admin_user:
        return

    logger = logging.getLogger(__name__)
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        # Every table with an `owner` column. New tables added later will be
        # picked up automatically because we only UPDATE when the column
        # exists; the explicit list documents intent.
        tables = [
            "sessions", "memories", "gallery_images", "user_tools",
            "comparisons", "documents", "signatures", "notes",
            "calendars", "calendar_events", "integrations",
            "scheduled_tasks", "task_runs", "crew_members",
            "gallery_albums", "gallery_people", "user_tool_data",
            "api_tokens", "webhooks",
        ]
        for table in tables:
            try:
                cursor = conn.execute(f"PRAGMA table_info({table})")
                columns = [row[1] for row in cursor.fetchall()]
                if "owner" in columns:
                    res = conn.execute(f"UPDATE {table} SET owner = ? WHERE owner IS NULL", (admin_user,))
                    if res.rowcount > 0:
                        logger.info(f"Assigned {res.rowcount} legacy rows in {table} to '{admin_user}'")
            except Exception as e:
                logger.warning(f"Legacy owner assignment for {table} failed: {e}")
        conn.commit()
    except Exception as e:
        logger.warning(f"Legacy owner migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

    # Also migrate memory.json
    mem_path = MEMORY_FILE
    try:
        if os.path.exists(mem_path):
            with open(mem_path, "r", encoding="utf-8") as f:
                memories = _json.load(f)
            changed = False
            for m in memories:
                if not m.get("owner"):
                    m["owner"] = admin_user
                    changed = True
            if changed:
                with open(mem_path, "w", encoding="utf-8") as f:
                    _json.dump(memories, f, ensure_ascii=False, indent=2)
                logger.info(f"Assigned {sum(1 for _ in memories)} legacy memories in memory.json to '{admin_user}'")
    except Exception as e:
        logger.warning(f"memory.json legacy migration failed: {e}")

    # Also migrate user_prefs.json to per-user format
    prefs_path = USER_PREFS_FILE
    try:
        if os.path.exists(prefs_path):
            from core.optional_json import read_optional_json, write_optional_json
            prefs = read_optional_json(prefs_path)
            if "_users" not in prefs and prefs:
                # Flat format → nest ordinary preferences under the admin
                # user. Foreground fallback is an explicit per-owner opt-in,
                # so auth-disabled consent must remain inert at the flat root
                # rather than becoming consent for the first named owner.
                foreground_keys = {
                    "foreground_fallback_enabled",
                    "foreground_model_fallbacks",
                }
                named_prefs = {
                    key: value
                    for key, value in prefs.items()
                    if key not in foreground_keys
                }
                new_prefs = {
                    key: prefs[key]
                    for key in foreground_keys
                    if key in prefs
                }
                new_prefs["_users"] = {admin_user: named_prefs}
                write_optional_json(prefs_path, new_prefs, indent=2)
                logger.info(f"Migrated user_prefs.json to per-user format under '{admin_user}'")
    except Exception as e:
        logger.warning(f"user_prefs.json migration failed: {e}")


def _migration_columns(conn, table_name: str) -> dict[str, dict]:
    """Return portable column metadata for an existing migration table."""
    schema = inspect(conn)
    if not schema.has_table(table_name):
        return {}
    return {column["name"]: column for column in schema.get_columns(table_name)}


def _migration_add_columns(conn, table_name: str, columns: dict[str, str]) -> set[str]:
    """Add missing columns and return the names created in this transaction."""
    if not inspect(conn).has_table(table_name):
        return set()
    existing = _migration_columns(conn, table_name)
    added = set()
    for column_name, column_definition in columns.items():
        if column_name not in existing:
            conn.execute(text(
                f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_definition}"
            ))
            added.add(column_name)
    return added


def _migrate_backfill_document_owner_from_session():
    """Backfill documents.owner from the owner of the linked chat session.

    Must run AFTER the owner column is added and BEFORE the blanket
    legacy-owner sweep, so session-linked docs get their *true* owner
    while only genuinely orphaned (sessionless) docs fall through to the
    admin assignment. Idempotent — only touches NULL-owner rows."""
    with engine.begin() as conn:
        columns = _migration_columns(conn, "documents")
        if not {"owner", "session_id"}.issubset(columns):
            return
        res = conn.execute(text(
            "UPDATE documents SET owner = ("
            "  SELECT s.owner FROM sessions s WHERE s.id = documents.session_id"
            ") WHERE owner IS NULL AND session_id IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM sessions s WHERE s.id = documents.session_id "
            "            AND s.owner IS NOT NULL)"
        ))
        if res.rowcount:
            logging.getLogger(__name__).info(
                f"Backfilled owner on {res.rowcount} session-linked documents")


def _migrate_add_tidy_verdict():
    """Add tidy_verdict column to documents table if missing."""
    with engine.begin() as conn:
        added = _migration_add_columns(conn, "documents", {"tidy_verdict": "VARCHAR"})
        if added:
            logging.getLogger(__name__).info("Added tidy_verdict column to documents")


def _migrate_add_doc_source_email_cols():
    """Add source-email provenance columns to documents (for the Sign-and-Reply flow)."""
    cols_to_add = {
        "source_email_uid":        "VARCHAR",
        "source_email_folder":     "VARCHAR",
        "source_email_account_id": "VARCHAR",
        "source_email_message_id": "VARCHAR",
    }
    with engine.begin() as conn:
        if not _migration_columns(conn, "documents"):
            return
        added = _migration_add_columns(conn, "documents", cols_to_add)
        for column_name in sorted(added):
            logging.getLogger(__name__).info(
                f"Added {column_name} column to documents"
            )
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_documents_source_email_message_id "
            "ON documents (source_email_message_id)"
        ))


def _migrate_add_calendar_source_email_cols():
    """Add provenance fields so email-created events can link back to the email."""
    cols_to_add = {
        "source_email_uid": "VARCHAR",
        "source_email_folder": "VARCHAR",
        "source_email_account_id": "VARCHAR",
        "source_email_message_id": "VARCHAR",
    }
    with engine.begin() as conn:
        if not _migration_columns(conn, "calendar_events"):
            return
        _migration_add_columns(conn, "calendar_events", cols_to_add)
        for column_name in (
            "source_email_uid", "source_email_account_id", "source_email_message_id"
        ):
            conn.execute(text(
                f"CREATE INDEX IF NOT EXISTS ix_calendar_events_{column_name} "
                f"ON calendar_events ({column_name})"
            ))

_TASK_AUTOMATION_COLUMNS = {
    "task_type": "VARCHAR DEFAULT 'llm'",
    "action": "VARCHAR",
    "trigger_type": "VARCHAR DEFAULT 'schedule'",
    "trigger_event": "VARCHAR",
    "trigger_count": "INTEGER",
    "trigger_counter": "INTEGER DEFAULT 0",
}
_LEGACY_TASK_REQUIRED = {"prompt": "TEXT", "schedule": "VARCHAR", "scheduled_time": "VARCHAR"}


def _rebuild_sqlite_scheduler_tables(conn, tables, required):
    """Relax the old scheduler declarations while preserving the original schemas."""
    for table, target in conn.exec_driver_sql('''
        SELECT t.name, fk."table"
        FROM main.sqlite_schema AS t JOIN pragma_foreign_key_list(t.name, 'main') AS fk
        WHERE t.type = 'table' AND lower(fk."table") IN ('scheduled_tasks', 'task_runs')
    '''):
        if table.lower() not in tables:
            raise RuntimeError(f"Scheduler migration cannot rebuild {target}: referenced by {table}")

    parent_sql = tables["scheduled_tasks"]
    for name in required:
        # Accept the historical simple declarations. A different constraint
        # shape must be reviewed before any table is replaced.
        declaration = rf'(?<=[,(])(\s*(?:{name}|"{name}"|`{name}`|\[{name}\])\s+{_LEGACY_TASK_REQUIRED[name]})\s+NOT\s+NULL(?=\s*[,\)])'
        parent_sql, count = re.subn(declaration, r"\1", parent_sql, flags=re.IGNORECASE)
        if count != 1:
            raise RuntimeError(f"Unsupported legacy scheduled_tasks declaration for {name}")

    quote = conn.dialect.identifier_preparer.quote_identifier
    copies = {}
    objects = {"index": [], "trigger": []}
    for table in tables:
        if conn.exec_driver_sql(f"PRAGMA main.foreign_key_check({quote(table)})").first():
            raise RuntimeError(f"Existing foreign key violation in {table}; scheduler migration stopped")
        for kind, name, sql in conn.exec_driver_sql('''
            SELECT type, name, sql FROM main.sqlite_schema
            WHERE lower(tbl_name) = ? AND type IN ('index', 'trigger') AND sql IS NOT NULL
            ORDER BY rowid
        ''', (table,)):
            objects[kind].append((name, sql))
        columns = ", ".join(
            quote(row[1]) for row in conn.exec_driver_sql(f"PRAGMA main.table_xinfo({quote(table)})")
            if row[6] == 0  # Generated columns are restored by their original declarations.
        )
        backup = quote(f"_scheduler_migration_{table}")
        conn.exec_driver_sql(f"CREATE TEMP TABLE {backup} ({columns})")
        conn.exec_driver_sql(f"INSERT INTO temp.{backup} SELECT {columns} FROM main.{quote(table)}")
        copies[table] = (backup, columns)

    # An implicit self-FK update during DROP TABLE can fire user triggers.
    for name, _ in objects["trigger"]:
        conn.exec_driver_sql(f"DROP TRIGGER main.{quote(name)}")

    # Remove the child before dropping the parent, so FK actions cannot erase
    # history. The original names are never renamed or retargeted by SQLite.
    for table in reversed(tables):
        conn.exec_driver_sql(f"DROP TABLE main.{quote(table)}")
    conn.exec_driver_sql(parent_sql)
    if "task_runs" in tables:
        conn.exec_driver_sql(tables["task_runs"])
    for _, sql in objects["index"]:
        conn.exec_driver_sql(sql)
    for table, (backup, columns) in copies.items():
        conn.exec_driver_sql(f"INSERT INTO main.{quote(table)} ({columns}) SELECT {columns} FROM temp.{backup}")
        conn.exec_driver_sql(f"DROP TABLE temp.{backup}")
    for _, sql in objects["trigger"]:
        conn.exec_driver_sql(sql)

    if any(not column["nullable"] for column in inspect(conn).get_columns("scheduled_tasks")
           if column["name"] in required):
        raise RuntimeError("Scheduler migration did not relax the legacy constraints")
    for table in tables:
        if conn.exec_driver_sql(f"PRAGMA main.foreign_key_check({quote(table)})").first():
            raise RuntimeError(f"Foreign key violation after rebuilding {table}")


def _upgrade_sqlite_scheduler(conn):
    # A dict in parent-first order also fixes the copy and restore order.
    tables = {}
    for table in ("scheduled_tasks", "task_runs"):
        sql = conn.exec_driver_sql(
            "SELECT sql FROM main.sqlite_schema WHERE type = 'table' AND lower(name) = ?", (table,)
        ).scalar_one_or_none()
        if sql is not None:
            tables[table] = sql
    if not tables:
        return  # Fresh schema is created by the models.
    if conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() != 1:
        raise RuntimeError("SQLite scheduler migration requires foreign key enforcement")
    for table in tables:
        missing = conn.exec_driver_sql('''
            SELECT fk."table" FROM pragma_foreign_key_list(?, 'main') AS fk
            WHERE NOT EXISTS (
                SELECT 1 FROM main.sqlite_schema
                WHERE type = 'table' AND name = fk."table" COLLATE NOCASE
            )
        ''', (table,)).first()
        if missing:
            raise RuntimeError(f"{table} references missing table {missing[0]}; restore a valid scheduler database")
    if "scheduled_tasks" not in tables:
        raise RuntimeError("Scheduler migration found task_runs without scheduled_tasks")

    schema = inspect(conn)
    columns = {column["name"]: column for column in schema.get_columns("scheduled_tasks")}
    required = [name for name in _LEGACY_TASK_REQUIRED if name in columns and not columns[name]["nullable"]]
    if required:
        _rebuild_sqlite_scheduler_tables(conn, tables, required)

    additions = {
        **_TASK_AUTOMATION_COLUMNS,
        "request_authority_json": "TEXT",
        "cron_expression": "VARCHAR",
        "then_task_id": "VARCHAR REFERENCES scheduled_tasks(id) ON DELETE SET NULL",
        "webhook_token": "VARCHAR",
        "crew_member_id": "TEXT",
        "character_id": "VARCHAR",
        "max_steps": "INTEGER",
        "email_results": "BOOLEAN DEFAULT TRUE",
        "notifications_enabled": "BOOLEAN DEFAULT TRUE",
    }
    for name, definition in additions.items():
        if name not in columns:
            conn.exec_driver_sql(f"ALTER TABLE scheduled_tasks ADD COLUMN {name} {definition}")
    if not conn.exec_driver_sql('''
        SELECT 1 FROM pragma_index_list('scheduled_tasks', 'main') AS idx
        JOIN pragma_index_info(idx.name, 'main') AS col
        WHERE idx."unique" AND NOT idx.partial
        GROUP BY idx.name HAVING count(*) = 1 AND max(col.name) = 'webhook_token'
    ''').first():
        conn.exec_driver_sql("CREATE UNIQUE INDEX ix_scheduled_tasks_webhook ON scheduled_tasks(webhook_token)")
    if "task_runs" in tables and "model" not in _migration_columns(conn, "task_runs"):
        conn.exec_driver_sql("ALTER TABLE task_runs ADD COLUMN model TEXT")
    if required:
        for table in tables:
            for index in sorted(Base.metadata.tables[table].indexes, key=lambda index: index.name):
                index.create(conn, checkfirst=True)
    _ensure_scheduler_indexes(conn)


def _ensure_scheduler_indexes(conn):
    """Create the scheduler lookup indexes that create_all adds only to new tables."""
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_scheduled_tasks_due ON scheduled_tasks (status, next_run)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_scheduled_tasks_event "
        "ON scheduled_tasks (trigger_type, trigger_event, status)"
    )


def _migrate_add_task_automation_columns():
    """Upgrade scheduler schema atomically; startup must propagate a failure."""
    try:
        with engine.begin() as conn:
            if conn.dialect.name == "sqlite":
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                _upgrade_sqlite_scheduler(conn)
                return

            columns = {column["name"]: column for column in inspect(conn).get_columns("scheduled_tasks")}
            for col_name, col_def in _TASK_AUTOMATION_COLUMNS.items():
                if col_name not in columns:
                    conn.execute(text(f"ALTER TABLE scheduled_tasks ADD COLUMN {col_name} {col_def}"))
            constrained = [name for name in _LEGACY_TASK_REQUIRED
                           if name in columns and not columns[name]["nullable"]]
            if constrained and conn.dialect.name != "postgresql":
                raise RuntimeError(
                    "scheduled_tasks nullable migration is unsupported for database "
                    f"dialect {conn.dialect.name}"
                )
            for name in constrained:
                conn.exec_driver_sql(f"ALTER TABLE scheduled_tasks ALTER COLUMN {name} DROP NOT NULL")
            _ensure_scheduler_indexes(conn)
    except Exception as e:
        logging.getLogger(__name__).warning(f"task automation migration: {e}")
        raise

def _migrate_add_email_oauth_columns():
    """Add Google OAuth and display_name columns to email_accounts if missing."""
    with engine.begin() as conn:
        _migration_add_columns(conn, "email_accounts", {
            "oauth_provider": "TEXT",
            "oauth_access_token": "TEXT",
            "oauth_refresh_token": "TEXT",
            "oauth_token_expiry": "TEXT",
            "display_name": "TEXT",
        })


def _migrate_add_oauth_config():
    """Add oauth_config column to mcp_servers table if missing."""
    with engine.begin() as conn:
        added = _migration_add_columns(conn, "mcp_servers", {"oauth_config": "TEXT"})
        if added:
            logging.getLogger(__name__).info("Added oauth_config column to mcp_servers")

def _migrate_add_mcp_tool_columns():
    """Add the disabled_tools and trusted columns to mcp_servers table if missing."""
    with engine.begin() as conn:
        added = _migration_add_columns(conn, "mcp_servers", {
            "disabled_tools": "TEXT", "trusted": "BOOLEAN DEFAULT FALSE"})
        if added:
            logging.getLogger(__name__).info("Added %s to mcp_servers", ", ".join(added))

def _migrate_add_mcp_oauth_tokens_column():
    """Add oauth_tokens column to mcp_servers table if missing.

    The model declares this column as EncryptedText, but the SQL type is plain
    TEXT on purpose: EncryptedText is a SQLAlchemy TypeDecorator that encrypts at
    the Python layer and stores the ciphertext as TEXT, so the DB column type is
    TEXT. This matches the existing encrypted columns (see _migrate_encrypt_*)."""
    with engine.begin() as conn:
        added = _migration_add_columns(conn, "mcp_servers", {"oauth_tokens": "TEXT"})
        if added:
            logging.getLogger(__name__).info("Added oauth_tokens column to mcp_servers")

def _migrate_add_task_v2_columns():
    """Add cron_expression, then_task_id, webhook_token to scheduled_tasks."""
    new_cols = {
        "cron_expression": "VARCHAR",
        "then_task_id": "VARCHAR",
        "webhook_token": "VARCHAR",
    }
    with engine.begin() as conn:
        if not _migration_columns(conn, "scheduled_tasks"):
            return
        _migration_add_columns(conn, "scheduled_tasks", new_cols)
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_scheduled_tasks_webhook "
            "ON scheduled_tasks (webhook_token)"
        ))
        if conn.dialect.name == "postgresql":
            then_task_fk = any(
                fk.get("constrained_columns") == ["then_task_id"]
                and fk.get("referred_table") == "scheduled_tasks"
                for fk in inspect(conn).get_foreign_keys("scheduled_tasks")
            )
            if not then_task_fk:
                conn.execute(text(
                    "ALTER TABLE scheduled_tasks "
                    "ADD CONSTRAINT fk_scheduled_tasks_then_task_id "
                    "FOREIGN KEY (then_task_id) REFERENCES scheduled_tasks(id) "
                    "ON DELETE SET NULL"
                ))
        logging.getLogger(__name__).info("Task v2 columns migration complete")

def _migrate_drop_ping_notes_tasks():
    """One-time cleanup: ping_notes and ping_events used to be seeded as
    user-facing tasks. They're now pure background scanners inside the
    scheduler (no LLM, don't belong in the Tasks UI). Remove existing rows
    + their runs for both. (tidy_sessions/documents/research stay as tasks.)"""
    targets = ("ping_notes", "ping_events")
    try:
        with engine.connect() as conn:
            for action in targets:
                conn.execute(text(
                    "DELETE FROM task_runs WHERE task_id IN "
                    "(SELECT id FROM scheduled_tasks WHERE action=:a)"
                ), {"a": action})
                r = conn.execute(text("DELETE FROM scheduled_tasks WHERE action=:a"), {"a": action})
                if r.rowcount:
                    logging.getLogger(__name__).info(f"Dropped {r.rowcount} {action} task row(s)")
            conn.commit()
    except Exception as e:
        logging.getLogger(__name__).debug(f"drop_ping_notes_tasks: {e}")


def _migrate_add_notifications_enabled():
    """Per-task notification on/off toggle (default ON)."""
    with engine.begin() as conn:
        added = _migration_add_columns(
            conn, "scheduled_tasks", {"notifications_enabled": "BOOLEAN DEFAULT TRUE"}
        )
        if added:
            logging.getLogger(__name__).info(
                "Added notifications_enabled column to scheduled_tasks"
            )


def _migrate_add_crew_member_id():
    """Add crew_member_id column to sessions and scheduled_tasks tables if missing."""
    with engine.begin() as conn:
        session_added = _migration_add_columns(
            conn, "sessions", {"crew_member_id": "TEXT"}
        )
        task_added = _migration_add_columns(
            conn, "scheduled_tasks", {"crew_member_id": "TEXT"}
        )
        if session_added:
            logging.getLogger(__name__).info("Added crew_member_id column to sessions")
        if task_added:
            logging.getLogger(__name__).info(
                "Added crew_member_id column to scheduled_tasks"
            )

def _migrate_add_assistant_columns():
    """Add is_default_assistant + timezone columns to crew_members for the personal-assistant feature."""
    with engine.begin() as conn:
        added = _migration_add_columns(conn, "crew_members", {
            "is_default_assistant": "BOOLEAN DEFAULT FALSE",
            "timezone": "TEXT",
        })
        if "is_default_assistant" in added:
            logging.getLogger(__name__).info(
                "Added is_default_assistant column to crew_members"
            )
        if "timezone" in added:
            logging.getLogger(__name__).info("Added timezone column to crew_members")





class Note(TimestampMixin, Base):
    """A Google Keep-style note or checklist."""
    __tablename__ = "notes"

    id         = Column(String, primary_key=True, index=True)
    owner      = Column(String, nullable=True, index=True)
    title      = Column(String, default="")
    content    = Column(Text, nullable=True)
    items      = Column(Text, nullable=True)       # JSON string of [{text, done}]
    note_type  = Column(String, default="note")     # "note" or "checklist"
    color      = Column(String, nullable=True)
    label      = Column(String, nullable=True)
    pinned     = Column(Boolean, default=False)
    archived   = Column(Boolean, default=False)
    due_date   = Column(String, nullable=True)
    source     = Column(String, default="user")     # "user" or "agent"
    session_id = Column(String, nullable=True)
    sort_order = Column(Integer, default=0)
    image_url  = Column(String, nullable=True)      # uploaded image URL (relative path)
    gallery_id = Column(String, nullable=True, index=True)  # stable Gallery image for drawings
    repeat     = Column(String, default="none")     # none, daily, weekly, monthly, yearly
    # Calendar reminders: UID of the CalendarEvent this reminder belongs to.
    # NULL for ordinary notes and for reminders created before this column.
    calendar_event_uid = Column(String, nullable=True, index=True)
    # Auto-AI fields — populated by /api/notes/{id}/classify. The classification
    # JSON shape is { kind, solvable, confidence, task_prompt, tools, items?: [...] }.
    # Content hash gates re-classification (avoid LLM spend on every save).
    ai_classification = Column(Text, nullable=True)
    ai_content_hash   = Column(String, nullable=True)
    # Chat session spawned by the note's "Agent" button (solve-this-todo).
    # The note shows a clickable tag that opens this session for review.
    agent_session_id  = Column(String, nullable=True)
    # The note as it was before the last agent edit (JSON: title, content,
    # items as stored, plus a digest of what the agent wrote), so the owner
    # can undo it while nobody has changed the note since.
    agent_undo        = Column(Text, nullable=True)


class NoteShare(TimestampMixin, Base):
    """Another account's access to a note: `view` (read) or `edit` (content,
    title and tasks). The owner stays on `Note.owner`; one row per
    collaborator."""
    __tablename__ = "note_shares"
    __table_args__ = (
        Index("ux_note_shares_note_user", "note_id", "shared_with", unique=True),
    )

    id          = Column(String, primary_key=True, index=True)
    note_id     = Column(String, ForeignKey("notes.id", ondelete="CASCADE"), nullable=False, index=True)
    shared_with = Column(String, nullable=False, index=True)  # username, lowercased
    permission  = Column(String, nullable=False, default="view")  # "view" | "edit"


class NoteVersion(Base):
    """An earlier state of a note, kept so its owner can go back to it.

    `fields` is the note's `core.note_agent_scope.UNDO_FIELDS` as stored just
    before a change (JSON), `source` what made that change: `agent`, `user`
    (a save in the window, a tick, an added task) or `restore`. `author` is
    the account that saved (a collaborator's edit stays in the owner's
    history); `session_id` the chat, for an agent edit. Written and read by
    core.note_versions only.
    """
    __tablename__ = "note_versions"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    note_id    = Column(String, ForeignKey("notes.id", ondelete="CASCADE"), nullable=False, index=True)
    owner      = Column(String, nullable=True, index=True)
    created_at = Column(DateTime, default=utcnow_naive, nullable=False)
    source     = Column(String, nullable=False)
    session_id = Column(String, nullable=True)
    author     = Column(String, nullable=True)
    fields     = Column(Text, nullable=False)
    digest     = Column(String, nullable=False)


class CalendarCal(TimestampMixin, Base):
    """A calendar (e.g. 'Personal', 'TimeTree')."""
    __tablename__ = "calendars"

    id    = Column(String, primary_key=True, index=True)
    owner = Column(String, nullable=True, index=True)
    name  = Column(String, nullable=False)
    color = Column(String, default="#5b8abf")
    source = Column(String, default="local")  # "local" or "caldav"
    # UUID of the CalDAV account in user prefs that owns this calendar.
    # NULL for local calendars and for CalDAV calendars created before
    # multi-account support was added (treated as "use any configured account").
    account_id = Column(String, nullable=True, index=True)
    caldav_base_url = Column(String, nullable=True)

    events = relationship("CalendarEvent", back_populates="calendar", cascade="all, delete-orphan")


class CalendarEvent(TimestampMixin, Base):
    """A calendar event."""
    __tablename__ = "calendar_events"

    uid         = Column(String, primary_key=True, index=True)
    calendar_id = Column(String, ForeignKey("calendars.id"), nullable=False, index=True)
    summary     = Column(String, nullable=False, default="")
    description = Column(Text, default="")
    location    = Column(String, default="")
    dtstart     = Column(DateTime, nullable=False, index=True)
    dtend       = Column(DateTime, nullable=False)
    all_day     = Column(Boolean, default=False)
    # True when dtstart/dtend are stored as UTC instants (set on import paths
    # that preserve the source TZID). False = legacy naive-local. Drives the
    # `Z`-suffix on serialization so the frontend interprets correctly.
    is_utc      = Column(Boolean, default=False, nullable=False)
    rrule       = Column(String, default="")
    recurrence_exdates = Column(Text, default="")  # JSON list of skipped occurrence starts
    tzid        = Column(String, nullable=True)
    color       = Column(String, nullable=True)  # per-event color override
    status      = Column(String, default="confirmed")  # confirmed, cancelled
    importance  = Column(String, default="normal")    # low | normal | high | critical
    event_type  = Column(String, nullable=True)        # work | personal | health | travel | meal | social | admin | other
    last_pinged = Column(DateTime, nullable=True)      # last time the assistant pinged about this event
    # "caldav" = pulled from a CalDAV server (so the sync may prune it when it
    # vanishes upstream). NULL/local = created locally (agent, email triage, or
    # a UI event whose write-back failed) and must NOT be pruned by the sync.
    origin      = Column(String, nullable=True, index=True)
    remote_href = Column(String, nullable=True)        # CalDAV object URL for updates/deletes
    remote_etag = Column(String, nullable=True)        # Last seen CalDAV ETag, when available
    caldav_sync_pending = Column(String, nullable=True) # create | update | delete retry marker
    # Provenance for events extracted from email. UID/folder form the frontend
    # deep link: #email=<folder>:<imap uid>.
    source_email_uid = Column(String, nullable=True, index=True)
    source_email_folder = Column(String, nullable=True)
    source_email_account_id = Column(String, nullable=True, index=True)
    source_email_message_id = Column(String, nullable=True, index=True)

    calendar = relationship("CalendarCal", back_populates="events")


class EmailCalendarInvitation(TimestampMixin, Base):
    """Revision/tombstone state for one owner's email invitation source."""
    __tablename__ = "email_calendar_invitations"

    id = Column(String, primary_key=True)
    owner = Column(String, nullable=False, index=True)
    sender = Column(String, nullable=False)
    source_uid = Column(String, nullable=False)
    recurrence_id = Column(String, nullable=False, default="")
    event_uid = Column(String, nullable=True)
    sequence = Column(Integer, nullable=False, default=0)
    stamp = Column(String, nullable=False, default="")
    cancelled = Column(Boolean, nullable=False, default=False)


class CalendarDeletedEvent(TimestampMixin, Base):
    """Hidden CalDAV delete tombstone retained until remote delete succeeds."""
    __tablename__ = "caldav_deleted_events"

    uid = Column(String, primary_key=True, index=True)
    owner = Column(String, nullable=True, index=True)
    calendar_id = Column(String, nullable=True, index=True)
    remote_href = Column(String, nullable=True)
    remote_etag = Column(String, nullable=True)
    caldav_base_url = Column(String, nullable=True)
    summary = Column(String, nullable=True)
    last_error = Column(Text, nullable=True)


class Integration(TimestampMixin, Base):
    """An external service connection (email, RSS, webhook, etc.)."""
    __tablename__ = "integrations"

    id     = Column(String, primary_key=True, index=True)
    owner  = Column(String, nullable=True, index=True)
    name   = Column(String, nullable=False)
    type   = Column(String, nullable=False)  # "email", "rss", "webhook"
    config = Column(JSON, nullable=True)     # type-specific config
    enabled = Column(Boolean, default=True)





def _migrate_email_account_default_invariant():
    """Normalize legacy duplicates and install durable at-most-one enforcement.

    Older databases only had a non-unique ``(owner, is_default)`` lookup index.
    Keep the oldest default deterministically in each normalized owner scope,
    then add the same partial functional unique index used for fresh schemas.
    """
    dialect_name = engine.dialect.name
    index_ddl = _EMAIL_ACCOUNT_DEFAULT_INDEX_DDL.get(dialect_name)
    if index_ddl is None:
        logger.warning(
            "Email-account default uniqueness is not available for database "
            "dialect %s; mutations remain serialized but are not protected by "
            "a database constraint",
            dialect_name,
        )
        return

    try:
        with engine.begin() as conn:
            if not inspect(conn).has_table(EmailAccount.__tablename__):
                return
            default_rows = conn.execute(text("""
                SELECT id, owner
                FROM email_accounts
                WHERE is_default IS TRUE
                ORDER BY
                    COALESCE(owner, ''),
                    CASE WHEN created_at IS NULL THEN 1 ELSE 0 END,
                    created_at,
                    id
            """)).mappings()
            seen_owner_keys = set()
            duplicate_ids = []
            for row in default_rows:
                owner_key = row["owner"] or ""
                if owner_key in seen_owner_keys:
                    duplicate_ids.append(row["id"])
                else:
                    seen_owner_keys.add(owner_key)

            for account_id in duplicate_ids:
                conn.execute(
                    text("UPDATE email_accounts SET is_default = :value WHERE id = :id"),
                    {"value": False, "id": account_id},
                )
            conn.execute(text(index_ddl))

        if duplicate_ids:
            logger.warning(
                "Normalized %d duplicate default email account(s) before "
                "installing %s",
                len(duplicate_ids),
                _EMAIL_ACCOUNT_DEFAULT_INDEX,
            )
    except Exception:
        # Starting without the constraint would silently retain the race this
        # migration is intended to close.  Fail startup so an operator sees and
        # can repair an incompatible schema instead of accepting unsafe writes.
        logger.exception("Failed to enforce the email-account default invariant")
        raise


def _migrate_seed_email_account():
    """Atomically seed one legacy default account when no account exists.

    Reading settings is intentionally done before taking the owner mutex.  The
    decisive emptiness check and insert share one locked transaction, so two
    application workers starting together cannot both seed a default row.
    """
    import json as _json
    import uuid as _uuid

    settings_file = Path(SETTINGS_FILE)
    if not settings_file.exists():
        return
    try:
        from core.optional_json import read_optional_json
        s = read_optional_json(settings_file, store="settings")
    except Exception:
        return

    imap_host = (s.get("imap_host") or "").strip()
    smtp_host = (s.get("smtp_host") or "").strip()
    if not imap_host and not smtp_host:
        return

    db = None
    try:
        if not inspect(engine).has_table(EmailAccount.__tablename__):
            return
        db = SessionLocal()
        lock_email_account_owner_mutations(db, "")
        if db.get(EmailLegacyMigrationState, "settings-import-v1") is not None:
            return
        existing = db.execute(text("SELECT COUNT(*) FROM email_accounts")).scalar() or 0
        # A previously configured account already supersedes flat settings.
        # Mark the import even then, so later deletion cannot resurrect it.
        db.add(EmailLegacyMigrationState(name="settings-import-v1"))
        if existing > 0:
            db.commit()
            return

        now = utcnow_naive()
        db.execute(text("""
            INSERT INTO email_accounts
              (id, owner, name, is_default, enabled,
               imap_host, imap_port, imap_user, imap_password, imap_starttls,
               smtp_host, smtp_port, smtp_user, smtp_password,
               from_address, created_at, updated_at)
            VALUES
              (:id, :owner, :name, :is_default, :enabled,
               :imap_host, :imap_port, :imap_user, :imap_password, :imap_starttls,
               :smtp_host, :smtp_port, :smtp_user, :smtp_password,
               :from_address, :created_at, :updated_at)
        """), {
            "id": _uuid.uuid4().hex,
            "owner": None,
            "name": "Default",
            "is_default": True,
            "enabled": True,
            "imap_host": imap_host,
            "imap_port": int(s.get("imap_port") or 993),
            "imap_user": s.get("imap_user") or "",
            "imap_password": s.get("imap_password") or "",
            "imap_starttls": bool(s.get("imap_starttls", True)),
            "smtp_host": smtp_host,
            "smtp_port": int(s.get("smtp_port") or 465),
            "smtp_user": s.get("smtp_user") or "",
            "smtp_password": s.get("smtp_password") or "",
            "from_address": s.get("email_from") or "",
            "created_at": now,
            "updated_at": now,
        })
        db.commit()
        logger.info("Seeded email_accounts 'Default' from settings.json")
    except Exception as e:
        if db is not None:
            db.rollback()
        logger.warning("seed email account migration: %s", e)
    finally:
        if db is not None:
            db.close()


def _legacy_single_user_owner(auth_file):
    """Only the historical top-level single-user format proves sole identity."""
    import re
    import stat
    from src.owner_identity import RESERVED_AUTH_USERNAMES

    from src.constants import USERNAME_MAX_LENGTH

    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate authentication key")
            result[key] = value
        return result

    path = Path(auth_file)
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return ""
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
                return ""
            data = json.load(handle, object_pairs_hook=unique_keys)
            after = os.fstat(handle.fileno())
            if not os.path.samestat(after, path.lstat()) or (
                opened.st_size, opened.st_mtime_ns
            ) != (after.st_size, after.st_mtime_ns):
                return ""
    except (OSError, ValueError, RecursionError):
        return ""
    if not isinstance(data, dict) or "users" in data or "deleting" in data:
        return ""
    username = data.get("username")
    hashed = data.get("password_hash")
    if not isinstance(username, str) or not isinstance(hashed, str):
        return ""
    owner = username.strip().lower()
    if not owner or len(owner) > USERNAME_MAX_LENGTH or owner in RESERVED_AUTH_USERNAMES or owner in (".", "..") or any(
        c in "/\\" or not c.isprintable() for c in owner
    ):
        return ""
    if not re.fullmatch(r"\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}", hashed):
        return ""
    return owner


def _assign_legacy_mailbox(db, row, owner, source):
    """Assign one unresolved row under both owner mutexes; audit atomically."""
    if str(row.owner or "").strip():
        raise ValueError("Mailbox already has an explicit owner")
    existing_default = db.query(EmailAccount.id).filter(
        func.lower(func.trim(EmailAccount.owner)) == owner,
        EmailAccount.is_default.is_(True),
    ).first()
    if existing_default:
        row.is_default = False
    row.owner = owner
    db.add(EmailAccountOwnershipResolution(
        account_id=row.id, assigned_owner=owner, source=source,
        resolved_at=utcnow_naive(),
    ))
    db.flush()


def _migrate_assign_ownerless_email_accounts(target_engine=None, *, auth_file=None) -> int:
    """Assess ownership once, before the historical auth format is upgraded.

    A current sole user, first admin or mailbox address is not evidence.
    If no trustworthy old single-user record exists, retain unresolved rows.
    The assessment and any assignments commit together, so restart cannot
    rerun the automatic policy against a different set of accounts.
    """
    eff_engine = target_engine if target_engine is not None else engine
    if not inspect(eff_engine).has_table("email_accounts"):
        return 0
    owner = _legacy_single_user_owner(auth_file or AUTH_FILE)
    factory = sessionmaker(bind=eff_engine)
    migrated = 0
    with factory.begin() as db:
        lock_email_account_owner_mutations(db, "", owner)
        if db.get(EmailLegacyMigrationState, "ownership-v1") is not None:
            return 0
        # Explicit evidence of another identity contradicts single-user
        # provenance, even if the old authentication file still exists.
        if owner and db.query(EmailAccount.id).filter(
            func.trim(func.coalesce(EmailAccount.owner, "")) != "",
            func.lower(func.trim(EmailAccount.owner)) != owner,
        ).first():
            owner = ""
        if owner:
            rows = db.query(EmailAccount).filter(
                func.trim(func.coalesce(EmailAccount.owner, "")) == "",
            ).order_by(EmailAccount.is_default.desc(), EmailAccount.id).all()
            for row in rows:
                _assign_legacy_mailbox(db, row, owner, "legacy-single-user")
                migrated += 1
        db.add(EmailLegacyMigrationState(name="ownership-v1"))
    if migrated:
        logger.info("Restored %d legacy mailbox ownership bindings from historical single-user auth", migrated)
    return migrated



# WARNING: Foreign-key enforcement is enabled globally for all SQLite connections.
# Any future migrations or schema changes that temporarily violate foreign-key
# constraints will fail. To perform such operations, foreign_keys must be
# temporarily disabled around the migration workflow.
def _migrate_add_task_authority_column():
    """Add support for request authority snapshots to existing task tables."""
    from sqlalchemy import inspect
    with engine.begin() as conn:
        columns = {column["name"] for column in inspect(conn).get_columns("scheduled_tasks")}
        if "request_authority_json" not in columns:
            conn.execute(text("ALTER TABLE scheduled_tasks ADD COLUMN request_authority_json TEXT"))
        if "timezone" not in columns:
            conn.execute(text("ALTER TABLE scheduled_tasks ADD COLUMN timezone VARCHAR"))


def _migrate_session_incarnation(target_engine=None):
    """Add detached-stream row identity without rewriting existing sessions."""
    with (target_engine if target_engine is not None else engine).begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql(
                "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS incarnation VARCHAR(32)"
            )
        else:
            if conn.dialect.name == "sqlite":
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            if "incarnation" not in {column["name"] for column in inspect(conn).get_columns("sessions")}:
                conn.exec_driver_sql("ALTER TABLE sessions ADD COLUMN incarnation VARCHAR(32)")


def init_db():
    """
    Initialize the database by creating all tables.
    Should be called when starting the application.
    """
    # Before anything can call secret_storage.encrypt(), which would create a
    # throwaway .app_key and hide the loss of the real one.
    key_evidence = _preflight_app_key_for_encrypted_rows()
    sqlite = engine.dialect.name == "sqlite"
    if sqlite:
        # Fail before other startup writes, including creation of run history.
        _migrate_add_task_automation_columns()
    _migrate_model_endpoints()
    Base.metadata.create_all(bind=engine)
    _migrate_session_incarnation()
    if sqlite:
        # create_all cannot add the CP019 session FK to an existing table.
        from src.agent_runtime.project_authority import ensure_project_tables
        raw = engine.raw_connection()
        try:
            ensure_project_tables(raw)
            raw.commit()
        except BaseException:
            raw.rollback()
            raise
        finally:
            raw.close()
    from src.settings import held_native_authority_enabled

    if held_native_authority_enabled():
        from src.agent_runtime.tool_policy_authority import ToolPolicyMigrationError, initialize_tool_policy

        if not sqlite:
            raise ToolPolicyMigrationError("Held native tool policy requires SQLite")
        initialize_tool_policy(engine)
    # Lock the DB file (and any SQLite sidecars) to 0o600 — it holds bearer-token
    # + bcrypt hashes and encrypted provider keys. POSIX only; safe_chmod no-ops
    # on Windows (ACL-restricted profile dir) and the path helper returns None for
    # Postgres / in-memory. Must stay AFTER create_all: the file is born here at
    # the umask default, and nothing below resets the mode. The path comes from
    # engine.url (SQLAlchemy's parsed URL), so a driver-qualified or query-tagged
    # DATABASE_URL still resolves to the real file instead of slipping through.
    db_path = _sqlite_db_path(engine.url)
    if db_path is not None:
        # Fail closed-loud on the main file: this is the only access control on
        # it, so if the chmod genuinely fails (read-only FS, foreign owner) an
        # operator should hear about it. safe_chmod also returns False as a
        # Windows no-op, so guard on IS_WINDOWS to avoid a spurious warning there.
        if not safe_chmod(db_path, 0o600) and not IS_WINDOWS:
            logger.warning(
                "Could not restrict %s to 0o600; it holds secrets and may be "
                "world-readable. Check filesystem permissions and ownership.",
                db_path,
            )
        # Re-lock any sidecars present at startup. New ones inherit the main
        # file's mode (now 0o600, since we set it first), and they're usually
        # absent here, but a stale -wal/-shm/-journal left by an older 0o644
        # install could still expose secret pages. Absent sidecars are the
        # normal case, not an error — only a failed chmod warrants a warning.
        for suffix in _SQLITE_SIDECARS:
            sidecar = db_path + suffix
            if (
                os.path.exists(sidecar)
                and not safe_chmod(sidecar, 0o600)
                and not IS_WINDOWS
            ):
                logger.warning(
                    "Could not restrict %s to 0o600; it may expose DB pages.",
                    sidecar,
                )
    # Preserve the SQLite permission boundary before writing recovery data.
    _migrate_encrypt_session_headers(verified_key_digest=key_evidence)
    _migrate_add_hidden_models_column()
    _migrate_add_cached_models_column()
    _migrate_add_pinned_models_column()
    _migrate_add_cookbook_serve_session_id_column()
    _migrate_add_notes_sort_order()
    _migrate_unify_notes()
    _migrate_fold_image_url()
    _migrate_note_legacy_fields_cleanup()
    _migrate_note_shares_cascade()
    _migrate_add_model_type_column()
    _migrate_add_model_endpoint_refresh_columns()
    _migrate_add_model_endpoint_image_api_column()
    _migrate_add_model_endpoint_owner_column()
    _migrate_add_provider_auth_id_column()
    _migrate_add_note_calendar_event_uid_column()
    _migrate_add_supports_tools_column()
    _migrate_add_model_tool_modes_column()
    _migrate_add_task_run_model_column()
    _migrate_add_owner_column()
    _migrate_add_document_archived_column()
    _migrate_add_last_message_at_column()
    _migrate_add_memory_extraction_enabled_column()
    _migrate_add_memory_injection_enabled_column()
    _migrate_add_skill_injection_enabled_column()
    _migrate_add_session_generation_settings_columns()
    _migrate_add_folder_column()
    _migrate_add_session_cwd_column()
    _migrate_add_session_endpoint_id_column()
    _migrate_add_session_is_incognito_column()
    _migrate_add_token_columns()
    _migrate_add_total_cost_usd()
    _migrate_add_mode_column()
    _migrate_add_multiuser_owner_columns()
    _migrate_add_gallery_caption_column()
    _migrate_add_api_token_scopes_column()
    _migrate_backfill_document_owner_from_session()
    _migrate_assign_legacy_owner()
    _migrate_add_tidy_verdict()
    _migrate_add_doc_source_email_cols()
    _migrate_add_calendar_source_email_cols()
    _migrate_add_oauth_config()
    _migrate_add_email_oauth_columns()
    if not sqlite:
        _migrate_add_task_automation_columns()
    _migrate_add_task_authority_column()
    _migrate_add_mcp_tool_columns()
    _migrate_add_mcp_oauth_tokens_column()
    _migrate_add_task_v2_columns()
    _migrate_add_notifications_enabled()
    _migrate_drop_ping_notes_tasks()
    _migrate_add_crew_member_id()
    _migrate_add_assistant_columns()
    _migrate_add_email_smtp_security()
    _migrate_email_account_default_invariant()
    _migrate_seed_email_account()
    _migrate_assign_ownerless_email_accounts()
    _migrate_add_calendar_metadata()
    _migrate_add_calendar_is_utc()
    _migrate_add_calendar_origin()
    _migrate_add_calendar_account_id()
    _migrate_add_caldav_sync_columns()
    _migrate_add_calendar_recurrence_exdates()
    _migrate_add_calendar_tzid()
    _migrate_add_note_gallery_id()
    _migrate_chat_messages_fts()
    _migrate_encrypt_email_passwords()
    _migrate_encrypt_signatures()
    _migrate_encrypt_endpoint_keys()
    _migrate_backfill_task_folders()


def _migrate_backfill_task_folders():
    """Backfill folder='Tasks' on pre-existing task/research sessions.

    Sessions created by the task scheduler (LLM tasks, action tasks, research
    runs) now set folder='Tasks' at creation time.  This migration tags any
    older sessions that predate that assignment.  Idempotent — only touches
    rows where folder is NULL or empty and the title matches known prefixes.
    """
    with engine.begin() as conn:
        columns = _migration_columns(conn, "sessions")
        if not {"folder", "name"}.issubset(columns):
            return
        res = conn.execute(text(
            "UPDATE sessions SET folder = 'Tasks' "
            "WHERE (folder IS NULL OR folder = '') "
            "AND (name LIKE '[Task] %' OR name LIKE '[Research] %')"
        ))
        if res.rowcount:
            logging.getLogger(__name__).info(
                f"Backfilled folder='Tasks' on {res.rowcount} task/research sessions")


# message_id is UNINDEXED in the FTS table, so filtering on it reads every
# indexed message. FTS5 keeps those rows in its documented %_content table,
# where c1 is message_id, and SQLite can index that like any other table.
_CHAT_FTS_MESSAGE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS ix_chat_messages_fts_message_id "
    "ON chat_messages_fts_content(c1)"
)
_CHAT_FTS_DELETE_MESSAGE_SQL = (
    "DELETE FROM chat_messages_fts WHERE rowid IN "
    "(SELECT id FROM chat_messages_fts_content WHERE c1 = {message_id})"
)


def _migrate_chat_messages_fts():
    """Create and backfill the session transcript FTS index for SQLite."""
    db_path = _sqlite_db_path(make_url(DATABASE_URL))
    if db_path is None:
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        fts_content_expr_new = (
            "CASE WHEN instr(COALESCE(new.content, ''), ';base64,') > 0 "
            "OR instr(COALESCE(new.content, ''), 'data:image/') > 0 "
            "OR instr(COALESCE(new.content, ''), 'data:audio/') > 0 "
            "THEN '[inline media omitted from search index]' "
            "ELSE COALESCE(new.content, '') END"
        )
        fts_content_expr_cm = (
            "CASE WHEN instr(COALESCE(cm.content, ''), ';base64,') > 0 "
            "OR instr(COALESCE(cm.content, ''), 'data:image/') > 0 "
            "OR instr(COALESCE(cm.content, ''), 'data:audio/') > 0 "
            "THEN '[inline media omitted from search index]' "
            "ELSE COALESCE(cm.content, '') END"
        )
        try:
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp._odysseus_fts5_probe USING fts5(content)")
            conn.execute("DROP TABLE IF EXISTS temp._odysseus_fts5_probe")
        except Exception as e:
            logging.getLogger(__name__).warning(f"chat_messages FTS migration skipped; FTS5 unavailable: {e}")
            return

        conn.executescript(
            f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS chat_messages_fts USING fts5(
                content,
                message_id UNINDEXED,
                session_id UNINDEXED,
                role UNINDEXED
            );

            DROP TRIGGER IF EXISTS chat_messages_fts_ai;
            DROP TRIGGER IF EXISTS chat_messages_fts_ad;
            DROP TRIGGER IF EXISTS chat_messages_fts_au;

            CREATE TRIGGER IF NOT EXISTS chat_messages_fts_ai
            AFTER INSERT ON chat_messages BEGIN
                INSERT INTO chat_messages_fts(content, message_id, session_id, role)
                VALUES ({fts_content_expr_new}, new.id, new.session_id, new.role);
            END;

            CREATE TRIGGER IF NOT EXISTS chat_messages_fts_ad
            AFTER DELETE ON chat_messages BEGIN
                {_CHAT_FTS_DELETE_MESSAGE_SQL.format(message_id="old.id")};
            END;

            CREATE TRIGGER IF NOT EXISTS chat_messages_fts_au
            AFTER UPDATE ON chat_messages BEGIN
                {_CHAT_FTS_DELETE_MESSAGE_SQL.format(message_id="old.id")};
                INSERT INTO chat_messages_fts(content, message_id, session_id, role)
                VALUES ({fts_content_expr_new}, new.id, new.session_id, new.role);
            END;
            """
        )
        try:
            conn.execute(_CHAT_FTS_MESSAGE_INDEX_SQL)
        except sqlite3.Error as e:
            # Only speed depends on this index; the triggers are correct without it.
            logging.getLogger(__name__).warning(f"chat_messages FTS message index skipped: {e}")

        # message_id is deliberately UNINDEXED in the FTS table.  A correlated
        # NOT EXISTS against it therefore becomes quadratic once the transcript
        # grows large, even when there is nothing left to backfill.  Build a
        # temporary indexed set only when the row counts show that reconciliation
        # is needed.  Normal inserts/updates/deletes stay synchronized by the
        # triggers above.
        chat_count = conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0]
        fts_count = conn.execute("SELECT COUNT(*) FROM chat_messages_fts").fetchone()[0]
        if chat_count != fts_count:
            conn.execute(
                "CREATE TEMP TABLE IF NOT EXISTS _odysseus_fts_message_ids "
                "(message_id TEXT PRIMARY KEY) WITHOUT ROWID"
            )
            conn.execute("DELETE FROM temp._odysseus_fts_message_ids")
            conn.execute(
                "INSERT OR IGNORE INTO temp._odysseus_fts_message_ids(message_id) "
                "SELECT message_id FROM chat_messages_fts"
            )
            conn.execute(
                f"""
                INSERT INTO chat_messages_fts(content, message_id, session_id, role)
                SELECT {fts_content_expr_cm}, cm.id, cm.session_id, cm.role
                FROM chat_messages cm
                LEFT JOIN temp._odysseus_fts_message_ids known ON known.message_id = cm.id
                WHERE known.message_id IS NULL
                """
            )
        _scrub_legacy_chat_message_fts_media(conn)
        conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"chat_messages FTS migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _scrub_legacy_chat_message_fts_media(conn) -> None:
    """Replace already-indexed inline media rows with searchable text only."""
    try:
        from src.attachment_refs import search_index_text
    except Exception as e:
        logging.getLogger(__name__).warning(f"chat_messages FTS media scrub skipped: {e}")
        return

    try:
        rows = conn.execute(
            """
            SELECT id, session_id, role, content
            FROM chat_messages
            WHERE instr(COALESCE(content, ''), ';base64,') > 0
               OR instr(COALESCE(content, ''), 'data:image/') > 0
               OR instr(COALESCE(content, ''), 'data:audio/') > 0
            """
        ).fetchall()
        for message_id, session_id, role, content in rows:
            conn.execute(_CHAT_FTS_DELETE_MESSAGE_SQL.format(message_id="?"), (message_id,))
            conn.execute(
                """
                INSERT INTO chat_messages_fts(content, message_id, session_id, role)
                VALUES (?, ?, ?, ?)
                """,
                (search_index_text(content), message_id, session_id, role),
            )
    except Exception as e:
        logging.getLogger(__name__).warning(f"chat_messages FTS media scrub failed: {e}")


def _migrate_add_email_smtp_security():
    """Add explicit SMTP security mode for Proton Bridge/custom local SMTP."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "email_accounts")
            if columns and "smtp_security" not in columns:
                conn.exec_driver_sql("ALTER TABLE email_accounts ADD COLUMN smtp_security TEXT DEFAULT 'ssl'")
                conn.exec_driver_sql(
                    "UPDATE email_accounts SET smtp_security = CASE "
                    "WHEN COALESCE(smtp_port, 465) = 587 THEN 'starttls' "
                    "WHEN COALESCE(smtp_port, 465) = 465 THEN 'ssl' "
                    "ELSE 'ssl' END "
                    "WHERE smtp_security IS NULL OR smtp_security = ''"
                )
                logging.getLogger(__name__).info("Migrated: added smtp_security column to email_accounts")
    except Exception as e:
        logging.getLogger(__name__).warning(f"smtp_security migration skipped: {e}")

# String columns that hold secret_storage ciphertext without an Encrypted*
# column type. EncryptedText / EncryptedJSON columns are found from the models.
_PLAIN_TYPED_ENCRYPTED_COLUMNS = (
    ("sessions", "headers_quarantine"),
)


def _encrypted_columns() -> list[tuple[str, str]]:
    """Every (table, column) whose values may carry the `enc:` prefix."""
    columns = set(_PLAIN_TYPED_ENCRYPTED_COLUMNS)
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if isinstance(column.type, (EncryptedText, EncryptedJSON)):
                columns.add((table.name, column.name))
    return sorted(columns)


def _app_key_file_paths() -> dict[str, Path]:
    """Persistent JSON stores whose selected fields use the application key."""
    from src.constants import (
        COOKBOOK_STATE_FILE,
        EMBEDDING_ENDPOINT_FILE,
        INTEGRATIONS_FILE,
        VAULT_FILE,
    )

    return {
        "vault": Path(VAULT_FILE),
        "settings": Path(SETTINGS_FILE),
        "integrations": Path(INTEGRATIONS_FILE),
        "embedding": Path(EMBEDDING_ENDPOINT_FILE),
        "cookbook": Path(COOKBOOK_STATE_FILE),
        "prefs": Path(USER_PREFS_FILE),
    }


def _file_app_key_values(store: str, data) -> list[tuple[str, object]]:
    """Inspect known credential locations, including malformed reserved subtrees."""
    from core.optional_json import inspect_store_credentials

    values, problems = inspect_store_credentials(store, data)
    if problems:
        logger.warning(
            "Retained unexpected credential-store shapes at %s; repair the original configuration offline.",
            ", ".join(sorted(problems)),
        )
    return values





def _iter_file_app_key_ciphertexts(file_paths=None):
    from src.secret_storage import SecretStorageError, is_encrypted

    paths = _app_key_file_paths() if file_paths is None else file_paths
    for store, raw_path in paths.items():
        path = Path(raw_path)
        try:
            from core.optional_json import read_optional_json

            data = read_optional_json(path, list if store == "integrations" else dict, warn_empty=True)
            candidates = _file_app_key_values(store, data)
        except Exception as exc:
            # Unknown or inaccessible state is not equivalent to a missing
            # optional file. Do not follow symlinks or replace it with defaults.
            raise SecretStorageError(
                f"Cannot inspect encrypted store {store} at {path} ({type(exc).__name__}). "
                "Keep the original file and app key; repair permissions or restore "
                "a verified regular JSON file from backup before restarting."
            ) from None
        for context, value in candidates:
            if isinstance(value, str) and is_encrypted(value):
                yield context, value


def _preflight_app_key_for_encrypted_rows(target_engine=None, *, file_paths=None) -> bytes | None:
    """Verify the key against persistent app-key ciphertext before writes.

    Must run before any migration that encrypts: secret_storage.encrypt()
    creates a new key when none exists, after which a missing key looks like a
    wrong key and every value encrypted during that boot is lost once the
    original key is restored. A present key must also decrypt stored
    ciphertext, so migrations never write under an unintended replacement key.

    Startup is refused when Fernet-shaped ciphertext exists and the key is
    missing, or when none of it decrypts with the present key. Values that
    only carry the `enc:` marker are not ciphertext under any key. Mixed
    failures do not establish which key belongs to unreadable values; retain
    them and report their locations. Return evidence of the exact key that
    authenticated at least one stored token, not proof it decrypts every value.
    """
    from src import secret_storage
    from src.secret_storage import (
        SecretDecryptionError,
        SecretStorageError,
        decrypt_strict,
        is_encrypted,
        is_fernet_shaped,
    )

    eff_engine = target_engine if target_engine is not None else engine
    plain_pattern = secret_storage._PREFIX + "%"
    json_pattern = '"' + secret_storage._PREFIX + '%"'
    verified = 0
    undecryptable: dict[str, int] = {}
    first_failure: SecretDecryptionError | None = None
    not_ciphertext: dict[str, int] = {}

    def verify(value: str, context: str) -> None:
        nonlocal verified, first_failure
        if not is_fernet_shaped(value):
            not_ciphertext[context] = not_ciphertext.get(context, 0) + 1
            return
        if not secret_storage.key_exists():
            raise SecretStorageError(
                f"Encrypted values exist in {context}, but the encryption key is missing at "
                f"{secret_storage._KEY_PATH}. Refusing to generate a new mismatched key; "
                "restore the original key file."
            )
        try:
            decrypt_strict(value, context=context)
        except SecretDecryptionError as exc:
            undecryptable[context] = undecryptable.get(context, 0) + 1
            if first_failure is None:
                first_failure = exc
            return
        verified += 1

    with eff_engine.connect() as conn:
        inspector = inspect(conn)
        for table, column in _encrypted_columns():
            if not inspector.has_table(table):
                continue
            if column not in {c["name"] for c in inspector.get_columns(table)}:
                continue
            if (table, column) == ("sessions", "headers_quarantine"):
                from core.session_header_migration import _check_quarantine

                for sid, raw in conn.execute(text(
                    "SELECT id, headers_quarantine FROM sessions WHERE headers_quarantine IS NOT NULL"
                ).execution_options(yield_per=1000)):
                    if _check_quarantine(raw, sid):
                        verified += 1
                continue
            if (table, column) == ("sessions", "headers"):
                from core.session_header_migration import iter_session_header_ciphertexts

                for _, value in iter_session_header_ciphertexts(conn):
                    verify(value, f"{table}.{column}")
                continue
            # The second pattern covers a legacy PostgreSQL JSON/JSONB scalar,
            # whose text representation wraps the ciphertext in JSON quotes.
            rows = conn.execute(
                text(
                    f'SELECT CAST("{column}" AS TEXT) FROM "{table}" '
                    f'WHERE CAST("{column}" AS TEXT) LIKE :plain '
                    f'OR CAST("{column}" AS TEXT) LIKE :json'
                ).execution_options(yield_per=1000),
                {"plain": plain_pattern, "json": json_pattern},
            )
            for (raw_value,) in rows:
                value = raw_value
                if isinstance(raw_value, str) and not is_encrypted(raw_value):
                    try:
                        decoded = json.loads(raw_value)
                    except (TypeError, ValueError):
                        decoded = None
                    if isinstance(decoded, str):
                        value = decoded
                if isinstance(value, str) and is_encrypted(value):
                    verify(value, f"{table}.{column}")

    for context, value in _iter_file_app_key_ciphertexts(file_paths):
        verify(value, context)

    if first_failure is not None and not verified:
        raise first_failure
    if undecryptable:
        logger.warning(
            "Left %d encrypted value(s) that do not decrypt with the active key unchanged: %s",
            sum(undecryptable.values()),
            ", ".join(f"{name} ({count})" for name, count in sorted(undecryptable.items())),
        )
    if not_ciphertext:
        logger.warning(
            "Left %d stored value(s) that carry the encryption marker but are not ciphertext unchanged: %s",
            sum(not_ciphertext.values()),
            ", ".join(f"{name} ({count})" for name, count in sorted(not_ciphertext.items())),
        )
    return secret_storage.existing_key_digest() if verified else None


def _migrate_encrypt_session_headers(
    target_engine=None, *, batch_size: int = 100, verified_key_digest: bytes | None = None
):
    """Encrypt any plaintext session headers in `sessions.headers`.

    Idempotent, dialect-aware (SQLite and PostgreSQL), and resumable in bounded
    batches. Refuses missing or unverified keys; preserves mixed unreadable
    headers in an encrypted same-row quarantine instead of discarding them.
    """
    from core.session_header_migration import migrate_encrypt_session_headers
    eff_engine = target_engine if target_engine is not None else engine
    return migrate_encrypt_session_headers(
        eff_engine, batch_size=batch_size, verified_key_digest=verified_key_digest
    )


def _migrate_encrypt_endpoint_keys():
    """Encrypt any plaintext provider API keys in model_endpoints. Idempotent;
    raw SQL so the EncryptedText decorator isn't applied twice."""
    try:
        from src.secret_storage import encrypt, is_encrypted
    except Exception as e:
        logger.warning(f"secret_storage import failed; skipping endpoint-key migration: {e}")
        return
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT id, api_key FROM model_endpoints")).fetchall()
            migrated = 0
            for rid, key in rows:
                if key and not is_encrypted(key):
                    conn.execute(text("UPDATE model_endpoints SET api_key = :k WHERE id = :id"),
                                 {"k": encrypt(key), "id": rid})
                    migrated += 1
            if migrated:
                conn.commit()
                logger.info(f"Encrypted plaintext API key on {migrated} endpoint row(s)")
    except Exception as e:
        logger.warning(f"Endpoint-key encryption migration skipped: {e}")


def _migrate_encrypt_signatures():
    """Encrypt any plaintext signature images still in the signatures table.
    Idempotent — rows already prefixed with `enc:` are skipped. Uses raw SQL
    so the EncryptedText type decorator isn't applied twice."""
    try:
        from src.secret_storage import encrypt, is_encrypted
    except Exception as e:
        logger.warning(f"secret_storage import failed; skipping signature migration: {e}")
        return
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT id, data_png, svg FROM signatures"
            )).fetchall()
            migrated = 0
            for rid, data_png, svg in rows:
                updates = {}
                if data_png and not is_encrypted(data_png):
                    updates["data_png"] = encrypt(data_png)
                if svg and not is_encrypted(svg):
                    updates["svg"] = encrypt(svg)
                if updates:
                    sets = ", ".join(f"{k} = :{k}" for k in updates)
                    conn.execute(text(f"UPDATE signatures SET {sets} WHERE id = :id"), {**updates, "id": rid})
                    migrated += 1
            if migrated:
                conn.commit()
                logger.info(f"Encrypted plaintext signature(s) on {migrated} row(s)")
    except Exception as e:
        logger.warning(f"Signature encryption migration skipped: {e}")


def _migrate_encrypt_email_passwords():
    """Encrypt plaintext passwords and OAuth tokens still in the email_accounts
    table. Idempotent: values already prefixed with `enc:` are skipped.
    Safe to run on every startup."""
    from src.secret_storage import encrypt, is_encrypted

    columns = ("imap_password", "smtp_password", "oauth_access_token", "oauth_refresh_token")
    migrated = 0
    try:
        with engine.begin() as conn:
            for row in conn.execute(text(f"SELECT id, {', '.join(columns)} FROM email_accounts")).mappings().all():
                updates = {name: encrypt(row[name]) for name in columns if row[name] and not is_encrypted(row[name])}
                if updates:
                    assignments = ", ".join(f"{name} = :{name}" for name in updates)
                    conn.execute(text(f"UPDATE email_accounts SET {assignments} WHERE id = :id"),
                                 {**updates, "id": row["id"]})
                    migrated += 1
    except Exception as e:
        logger.warning(f"Password migration failed (will retry next start): {e}")
        return
    if migrated:
        logger.info(f"Encrypted plaintext secrets on {migrated} email account row(s)")


def _migrate_add_calendar_is_utc():
    """Add is_utc column to calendar_events so imported events can preserve
    their original UTC timestamps (Z-suffix on the wire) without touching
    legacy naive-local rows."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "calendar_events")
            if columns and "is_utc" not in columns:
                conn.exec_driver_sql("ALTER TABLE calendar_events ADD COLUMN is_utc BOOLEAN DEFAULT FALSE NOT NULL")
                logging.getLogger(__name__).info("Migrated: added 'is_utc' column to calendar_events")
    except Exception as e:
        logging.getLogger(__name__).warning(f"is_utc migration failed: {e}")

def _migrate_add_calendar_origin():
    """Add `origin` to calendar_events so the CalDAV sync can tell server-pulled
    rows (prunable when they vanish upstream) from locally-created ones (agent /
    email triage / failed write-back), which must never be pruned. Idempotent."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "calendar_events")
            if columns and "origin" not in columns:
                conn.exec_driver_sql("ALTER TABLE calendar_events ADD COLUMN origin TEXT")
                conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_calendar_events_origin ON calendar_events(origin)")
                logging.getLogger(__name__).info("Migrated: added 'origin' column to calendar_events")
    except Exception as e:
        logging.getLogger(__name__).warning(f"calendar_events.origin migration failed: {e}")

def _migrate_add_calendar_account_id():
    """Add `account_id` to calendars so each CalDAV-backed calendar knows which
    credential set (from caldav_accounts in user prefs) owns it. Idempotent."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "calendars")
            if columns and "account_id" not in columns:
                conn.exec_driver_sql("ALTER TABLE calendars ADD COLUMN account_id TEXT")
                conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_calendars_account_id ON calendars(account_id)")
                logging.getLogger(__name__).info("Migrated: added 'account_id' column to calendars")
    except Exception as e:
        logging.getLogger(__name__).warning(f"calendars.account_id migration failed: {e}")

def _migrate_add_caldav_sync_columns():
    """Add remote CalDAV metadata used for bidirectional sync."""
    try:
        with engine.begin() as conn:
            ev_columns = _migration_columns(conn, "calendar_events")
            if ev_columns and "remote_href" not in ev_columns:
                conn.exec_driver_sql("ALTER TABLE calendar_events ADD COLUMN remote_href TEXT")
            if ev_columns and "remote_etag" not in ev_columns:
                conn.exec_driver_sql("ALTER TABLE calendar_events ADD COLUMN remote_etag TEXT")
            if ev_columns and "caldav_sync_pending" not in ev_columns:
                conn.exec_driver_sql("ALTER TABLE calendar_events ADD COLUMN caldav_sync_pending TEXT")

            cal_columns = _migration_columns(conn, "calendars")
            if cal_columns and "caldav_base_url" not in cal_columns:
                conn.exec_driver_sql("ALTER TABLE calendars ADD COLUMN caldav_base_url TEXT")
    except Exception as e:
        logging.getLogger(__name__).warning(f"CalDAV sync metadata migration failed: {e}")



def _migrate_add_calendar_metadata():
    """Add importance/event_type/last_pinged columns to calendar_events table."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "calendar_events")
            if columns and "importance" not in columns:
                conn.exec_driver_sql("ALTER TABLE calendar_events ADD COLUMN importance TEXT DEFAULT 'normal'")
            if columns and "event_type" not in columns:
                conn.exec_driver_sql("ALTER TABLE calendar_events ADD COLUMN event_type TEXT")
            if columns and "last_pinged" not in columns:
                timestamp_type = "DATETIME" if conn.dialect.name == "sqlite" else "TIMESTAMP"
                conn.exec_driver_sql(f"ALTER TABLE calendar_events ADD COLUMN last_pinged {timestamp_type}")
    except Exception as e:
        logging.getLogger(__name__).warning(f"calendar_events migration failed: {e}")

def _migrate_add_calendar_recurrence_exdates():
    """Add skipped recurrence occurrences for deleting one instance of a series."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "calendar_events")
            if columns and "recurrence_exdates" not in columns:
                conn.exec_driver_sql("ALTER TABLE calendar_events ADD COLUMN recurrence_exdates TEXT DEFAULT ''")
    except Exception as e:
        logging.getLogger(__name__).warning(f"calendar_events recurrence_exdates migration failed: {e}")

def _migrate_add_calendar_tzid():
    """Store the source TZID so imported recurring events expand in their own zone."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "calendar_events")
            if columns and "tzid" not in columns:
                conn.exec_driver_sql("ALTER TABLE calendar_events ADD COLUMN tzid TEXT")
    except Exception as e:
        logging.getLogger(__name__).warning(f"calendar_events tzid migration failed: {e}")

def _migrate_add_note_gallery_id():
    """Keep a drawn note linked to one Gallery image across edits."""
    try:
        with engine.begin() as conn:
            columns = _migration_columns(conn, "notes")
            if columns and "gallery_id" not in columns:
                conn.exec_driver_sql("ALTER TABLE notes ADD COLUMN gallery_id VARCHAR")
                conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_notes_gallery_id ON notes(gallery_id)")
    except Exception as e:
        logging.getLogger(__name__).warning(f"notes gallery_id migration failed: {e}")

def get_db():
    """
    Dependency to get a database session.
    Used in FastAPI routes to inject database sessions.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

from contextlib import contextmanager
from typing import Generator

@contextmanager
def get_db_session() -> Generator:
    """Context manager for database sessions"""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

def bulk_insert_messages(session_id: str, messages: list):
    """Efficiently insert multiple messages"""
    with get_db_session() as db:
        db.bulk_insert_mappings(
            ChatMessage,
            [
                {
                    'session_id': session_id,
                    'role': msg['role'],
                    'content': msg['content'],
                    'timestamp': utcnow_naive()
                }
                for msg in messages
            ]
        )

def cleanup_old_sessions(days: int = 30):
    """Remove sessions older than specified days"""
    from datetime import timedelta
    
    with get_db_session() as db:
        cutoff_date = utcnow_naive() - timedelta(days=days)
        
        deleted_count = db.query(Session).filter(
            Session.archived == True,
            Session.last_accessed < cutoff_date,
            Session.is_important == False
        ).delete()
        
        return deleted_count

def get_session_stats():
    """Get database statistics"""
    with get_db_session() as db:
        return _database_stats.session_counts(db, Session, ChatMessage, Memory)

def get_detailed_stats():
    """Get comprehensive database statistics including file size"""
    stats = get_session_stats()
    stats['database_size_mb'] = _database_stats.database_size_mb(DATABASE_URL)
    return stats

def update_session_last_accessed(session_id: str):
    """Update the last_accessed timestamp for a session"""
    with get_db_session() as db:
        db_session = db.query(Session).filter(Session.id == session_id).first()
        if db_session:
            db_session.last_accessed = utcnow_naive()
            db.commit()
            return True
    return False

def get_session_mode(session_id: str):
    """Return a session's persisted `mode`, or None if unset/unknown.

    Best-effort: never raises (returns None on any DB error) so callers on hot
    request paths needn't guard it. Routed through get_db_session() so the
    connection is always returned to the pool."""
    try:
        with get_db_session() as db:
            return db.query(Session.mode).filter(Session.id == session_id).scalar()
    except Exception:
        logger.warning("Failed to read mode for session %s", session_id)
        return None

def set_session_mode(session_id: str, mode: str, *, session_identity=None) -> bool:
    """Persist a session's `mode`. Best-effort: never raises, returns success.

    Routed through get_db_session() so a failure mid-write (e.g. a SQLite
    'database is locked' under concurrent streams) still returns the connection
    to the pool instead of leaking it — repeated leaks would exhaust it."""
    try:
        with get_db_session() as db:
            query = db.query(Session).filter(Session.id == session_id)
            if session_identity is not None:
                owner, incarnation = session_identity
                query = query.filter(Session.incarnation == incarnation)
                if not is_local_operator(owner):
                    query = query.filter(Session.owner == owner)
            query.update({"mode": mode})
        return True
    except Exception:
        logger.warning("Failed to persist mode %r for session %s", mode, session_id)
        return False

def get_session_by_id(session_id: str):
    """Get a session by ID"""
    with get_db_session() as db:
        return db.query(Session).filter(Session.id == session_id).first()


def archive_session(session_id: str):
    """Archive a session"""
    with get_db_session() as db:
        session = db.query(Session).filter(Session.id == session_id).first()
        if session:
            session.archived = True
            db.commit()
            return True
    return False

# Initialize the database by creating all tables


init_db()
