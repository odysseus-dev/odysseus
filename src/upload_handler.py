# src/upload_handler.py
import contextlib
import os
import re
import json
import uuid
import time
import hashlib
import mimetypes
import shutil
import tempfile
import threading
import stat
from datetime import datetime, timedelta
from typing import Dict, Any, Optional
from fastapi import HTTPException, UploadFile

from src.owner_identity import auth_disabled
from src.path_confinement import confine, is_inside
from src.upload_deletion import (
    DeletionPaths, UploadCleanupSafetyError, legacy_reference_at, unlink_confined_upload,
)
from src.upload_reference_guard import (
    UploadReferenceBusy, hold_reference_until_transaction_end, owner_reference_lock,
)
from src.upload_limits import format_byte_limit, get_chat_upload_max_bytes


def secure_filename(filename: str) -> str:
    """Sanitize a filename (replaces werkzeug.utils.secure_filename)."""
    import unicodedata
    filename = unicodedata.normalize("NFKD", filename)
    filename = filename.encode("ascii", "ignore").decode("ascii")
    # Replace path separators with underscores
    for sep in (os.sep, os.altsep or "", "/", "\\"):
        if sep:
            filename = filename.replace(sep, "_")
    # Keep only safe characters
    filename = re.sub(r"[^\w\s\-.]", "", filename).strip()
    filename = re.sub(r"[\s]+", "_", filename)
    # Don't allow dotfiles
    filename = filename.lstrip(".")
    return filename or "unnamed"
import logging

logger = logging.getLogger(__name__)

UploadIndexFileSignature = tuple[
    str,
    Optional[int],
    Optional[int],
    Optional[int],
    Optional[int],
    Optional[int],
]
UploadIndexSignature = tuple[UploadIndexFileSignature, ...]


# New IDs use shorter extensions. Legacy IDs can occupy the full 255 ASCII
# characters of a supported filename component (32 hex digits plus a dot).
_NEW_UPLOAD_EXTENSION_MAX = 32
_LEGACY_UPLOAD_EXTENSION_MAX = 255 - 32 - 1
_UPLOAD_ID_PATTERN = rf"[0-9a-fA-F]{{32}}(?:\.[A-Za-z0-9]{{1,{_LEGACY_UPLOAD_EXTENSION_MAX}}})?"
UPLOAD_ID_RE = re.compile(rf"^{_UPLOAD_ID_PATTERN}$")
UPLOAD_ID_TOKEN_RE = re.compile(
    rf"(?<![0-9a-fA-F])({_UPLOAD_ID_PATTERN})(?![A-Za-z0-9]|\.[A-Za-z0-9])"
)
INTERNAL_UPLOAD_URL_RE = re.compile(
    r"(?:odysseus://attachment/|/api/upload/)"
    rf"({_UPLOAD_ID_PATTERN})"
    r"(?=$|[\s\"'<>\[\](){},;!?:&#]|\.(?![A-Za-z0-9]))"
)
# `<!--\s*pdf(?:_form)?_source\b[^>]*\bupload_id=["'](id)["'][^>]*-->` and
# `\[Attachment:[^\]\r\n]*\|\s*id=(id)(?:\s*\||\s*\])` are matched by the
# forward-only scanners below. As single regexes, every opener in a run with no
# closing `>` / `]` rescanned to the end of that run: O(n^2) on chat content,
# which is unbounded on persisted assistant output (CodeQL py/polynomial-redos).
_PDF_SOURCE_OPEN_RE = re.compile(r"<!--\s*pdf(?:_form)?_source\b", re.IGNORECASE)
_PDF_SOURCE_ID_RE = re.compile(
    rf"\bupload_id=[\"']({_UPLOAD_ID_PATTERN})[\"']",
    re.IGNORECASE,
)
_ATTACHMENT_REFERENCE_OPEN_RE = re.compile(r"\[Attachment:", re.IGNORECASE)
_ATTACHMENT_REFERENCE_STOP_RE = re.compile(r"[\]\r\n]")
_ATTACHMENT_REFERENCE_TAIL_RE = re.compile(
    rf"\|\s*id=({_UPLOAD_ID_PATTERN})(?:\s*\||\s*\])",
    re.IGNORECASE,
)


def _pdf_source_upload_ids(value: str) -> list[str]:
    """IDs from `<!-- pdf_source ... upload_id="<id>" ... -->` comments.

    Every opener before the next `>` shares that `>`: the comment matches only
    if `--` sits right before it, and then with the last `upload_id=` (the
    greedy `[^>]*` backtracks from the right). Otherwise all of those openers
    fail together, so the scan resumes after the `>`.
    """
    found: list[str] = []
    pos = 0
    while True:
        opener = _PDF_SOURCE_OPEN_RE.search(value, pos)
        if opener is None:
            return found
        close = value.find(">", opener.end())
        if close < 0:
            return found
        if value[close - 2:close] == "--":
            last = None
            for last in _PDF_SOURCE_ID_RE.finditer(value, opener.end(), close):
                pass
            if last is not None:
                found.append(last.group(1))
        pos = close + 1


def _attachment_reference_ids(value: str) -> list[str]:
    """IDs from `[Attachment: name | id=<id> | ...]` reference lines.

    The label scan stops at the first `]`/CR/LF, so every opener before that
    stop shares it and can only use the last `|` (scanning right to left)
    whose tail matches. If none does, all of those openers fail together and
    the scan resumes at the stop.
    """
    found: list[str] = []
    pos = 0
    while True:
        opener = _ATTACHMENT_REFERENCE_OPEN_RE.search(value, pos)
        if opener is None:
            return found
        stop = _ATTACHMENT_REFERENCE_STOP_RE.search(value, opener.end())
        end = stop.start() if stop else len(value)
        tail = None
        pipe = value.rfind("|", opener.end(), end)
        while pipe >= 0:
            tail = _ATTACHMENT_REFERENCE_TAIL_RE.match(value, pipe)
            if tail is not None:
                break
            pipe = value.rfind("|", opener.end(), pipe)
        if tail is None:
            pos = end
        else:
            found.append(tail.group(1))
            pos = tail.end()


def is_valid_upload_id(upload_id: str) -> bool:
    """Return True when *upload_id* matches the canonical uploads.json id format."""
    return UPLOAD_ID_RE.fullmatch(upload_id or "") is not None


def extract_upload_ids(value: Any) -> set[str]:
    """Return canonical upload IDs embedded in a persisted URL/text value."""
    if not isinstance(value, str) or not value:
        return set()
    return set(UPLOAD_ID_TOKEN_RE.findall(value))


def extract_cleanup_upload_ids(value: Any) -> set[str]:
    """Conservative reference discovery for current and historical uploads.

    Keep public validators unchanged. Include canonical matches as well as
    legacy matches so punctuation cannot hide a valid ID.
    """
    if not isinstance(value, str) or not value:
        return set()
    found = set()
    # Every historical UUID name has a canonical prefix. Expand only at
    # a suffix boundary rather than scanning the whole persisted body twice.
    for match in UPLOAD_ID_TOKEN_RE.finditer(value):
        upload_id = match.group(1)
        found.add(upload_id)
        end = match.end(1)
        if end < len(value) and (
            value[end] in "-_" or (len(upload_id) == 32 and value[end] == ".")
        ):
            historical = legacy_reference_at(value, match.start(1))
            if historical:
                found.add(historical)
    return found


def extract_internal_upload_ids(value: Any) -> set[str]:
    """Return IDs from explicit internal upload references only.

    Cleanup intentionally uses :func:`extract_upload_ids` conservatively, but
    write-time reservation must not treat an arbitrary 32-hex checksum in note
    or calendar text as an upload reference. Nested JSON-like values are
    supported because note checklist items are persisted as structured data.
    """
    if isinstance(value, dict):
        found: set[str] = set()
        for nested in value.values():
            found.update(extract_internal_upload_ids(nested))
        return found
    if isinstance(value, (list, tuple, set)):
        found: set[str] = set()
        for nested in value:
            found.update(extract_internal_upload_ids(nested))
        return found
    if not isinstance(value, str) or not value:
        return set()
    return (
        set(INTERNAL_UPLOAD_URL_RE.findall(value))
        | set(_pdf_source_upload_ids(value))
        | set(_attachment_reference_ids(value))
    )


def reserve_upload_references(
    upload_handler: Any,
    owner: Optional[str],
    *values: Any,
    db=None,
) -> Optional[str]:
    """Reserve upload IDs in values before a caller persists references.

    Returns the first ID that cannot be owner-checked/reserved, otherwise
    ``None``. A missing handler is treated as no-op for backward-compatible
    route factories; production wires the shared UploadHandler instance.
    """
    if upload_handler is None:
        return None
    upload_ids: set[str] = set()
    for value in values:
        upload_ids.update(extract_internal_upload_ids(value))
    return reserve_upload_ids(upload_handler, owner, upload_ids, db=db)


def reserve_upload_ids(
    upload_handler: Any,
    owner: Optional[str],
    upload_ids: Any,
    *,
    db=None,
) -> Optional[str]:
    """Owner-reserve canonical IDs from a trusted structured reference field."""
    if upload_handler is None:
        return None
    canonical_ids = {
        str(upload_id).strip()
        for upload_id in (upload_ids or [])
        if is_valid_upload_id(str(upload_id).strip())
    }
    if canonical_ids and db is not None and isinstance(upload_handler, UploadHandler):
        try:
            hold_reference_until_transaction_end(db, upload_handler.upload_dir, owner)
        except (OSError, UploadReferenceBusy, TypeError):
            return min(canonical_ids)
    for upload_id in sorted(canonical_ids):
        try:
            resolved = upload_handler.reserve_upload(
                upload_id,
                owner=owner,
                allow_admin=False,
            )
        except Exception:
            resolved = None
        if not resolved:
            return upload_id
    return None


def reserve_message_upload_references(
    upload_handler: Any,
    owner: Optional[str],
    content: Any,
    metadata: Any = None,
    *,
    db=None,
) -> Optional[str]:
    """Reserve explicit chat references, including structured attachment IDs."""
    upload_ids = extract_internal_upload_ids(content)
    if metadata not in (None, ""):
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        if not isinstance(metadata, dict):
            raise ValueError("message metadata must be a JSON object")
        upload_ids.update(extract_internal_upload_ids(metadata))
        from src.attachment_refs import attachment_refs_from_metadata

        upload_ids.update(
            str(ref.get("attachment_id") or "").strip()
            for ref in attachment_refs_from_metadata(metadata)
            if ref.get("attachment_id")
        )
    return reserve_upload_ids(upload_handler, owner, upload_ids, db=db)


def _build_upload_id(safe_filename: str) -> str:
    """Build a unique upload id whose extension matches UPLOAD_ID_RE.

    secure_filename keeps '_' and '-', so an extension like '.jpg-1' (the
    suffix browsers append to duplicate downloads) or '.v1_final' produced an
    id that failed is_valid_upload_id, making the saved file permanently
    unreadable (every read path gates on validate_upload_id). Sanitize the
    extension to the single-alnum shape the id contract requires.
    """
    _, ext = os.path.splitext(safe_filename or "")
    ext = re.sub(r"[^A-Za-z0-9]", "", ext)[:_NEW_UPLOAD_EXTENSION_MAX]
    return uuid.uuid4().hex + (("." + ext) if ext else "")


class UploadHandler:
    def __init__(self, base_dir: str, upload_dir: str):
        self.base_dir = base_dir
        self.upload_dir = upload_dir
        self.max_upload_size = get_chat_upload_max_bytes()
        self.max_concurrent_uploads = 3
        self.cleanup_days = 30
        # Per-IP per-minute cap. save_upload() counts EACH file, and the chat
        # composer lets a user attach up to MAX_FILES (10, static/js/fileHandler.js)
        # in one batch — so this must comfortably exceed 10, or a single 6+ file
        # attach is rejected mid-batch (issue #1346: "5 work, 6 fail"). Headroom for
        # a few full batches per minute.
        self.upload_rate_limit = 60  # max 60 file-uploads per minute per IP
        self.upload_rate_window = 60  # 60 seconds
        
        # Track upload rates
        self.upload_rate_log: Dict[str, list] = {}
        self._upload_rate_lock = threading.Lock()
        self._running_uploads: Dict[str, int] = {}
        self._upload_rate_counter = 0
        self._upload_rate_max_entries = 1000
        # Serialise the read-modify-write of uploads.json within one
        # Python process. Scope: single FastAPI worker (the default
        # uvicorn deployment). Cross-process / multi-worker deployments
        # need an additional file-level lock (flock) or a database;
        # the atomic-rename write below keeps on-disk state consistent
        # on its own but does not serialise writers across processes.
        self._index_lock = threading.Lock()
        self._deletion_guard_state = threading.local()
        self._upload_guard_state = threading.local()
        
        # Create upload directory
        os.makedirs(self.upload_dir, exist_ok=True)
        
        # Initialize file detector
        try:
            import magic
            self.file_detector = magic.Magic(mime=True)
        except Exception:
            self.file_detector = None
            logger.warning("python-magic not available, falling back to basic detection")

        # In-memory index cache to avoid O(N) disk I/O on every request
        self._index_cache: Optional[Dict[str, Any]] = None
        self._index_signature: Optional[UploadIndexSignature] = None
    
    def inside_base_dir(self, path: str) -> bool:
        """Check if path is inside base directory"""
        return is_inside(self.base_dir, path)
    
    def get_upload_dir(self):
        """Get date-based upload directory"""
        now = datetime.now()
        upload_dir = os.path.join(self.upload_dir, now.strftime("%Y"), now.strftime("%m"), now.strftime("%d"))
        os.makedirs(upload_dir, exist_ok=True)
        return upload_dir
    
    def calculate_file_hash(self, file_obj) -> str:
        """Calculate SHA-256 hash of file content."""
        file_obj.seek(0)
        hash_sha256 = hashlib.sha256()
        for chunk in iter(lambda: file_obj.read(4096), b""):
            hash_sha256.update(chunk)
        file_obj.seek(0)
        return hash_sha256.hexdigest()
    
    def detect_content_type(self, file_obj, original_filename: str) -> str:
        """Detect MIME type based on file content, with extension fallback."""
        content_type = "application/octet-stream"
        if self.file_detector:
            try:
                file_obj.seek(0)
                content_type = self.file_detector.from_buffer(file_obj.read(1024))
                file_obj.seek(0)
            except Exception as e:
                logger.warning(f"Failed to detect content type: {e}")
        
        if not content_type or content_type == "application/octet-stream":
            _, ext = os.path.splitext(original_filename.lower())
            if ext:
                content_type = mimetypes.guess_type(original_filename)[0] or content_type
        
        return content_type
        
    def is_image_file(self, filename: str, content_type: str = None) -> bool:
        """Check if a file is an image based on extension or content type."""
        image_extensions = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}
        image_mime_types = {
            'image/png', 'image/jpeg', 'image/jpg', 'image/webp', 'image/gif'
        }
        
        # Check by extension
        _, ext = os.path.splitext(filename.lower())
        if ext in image_extensions:
            return True
            
        # Check by content type if provided
        if content_type and content_type in image_mime_types:
            return True
            
        return False
        
    def is_document_file(self, filename: str, content_type: str = None) -> bool:
        """Check if a file is a document based on extension or content type."""
        document_extensions = {
            '.pdf', '.doc', '.docx', '.xlsx', '.pptx', '.xls', '.epub',
            '.txt', '.py', '.js', '.html', '.htm',
            '.css', '.json', '.md', '.csv', '.log', '.xml', '.yml',
            '.yaml', '.nix', '.sql', '.sh', '.bash', '.c', '.cpp', '.h',
            '.java', '.go', '.rs', '.php', '.rb', '.ts', '.jsx', '.tsx',
            '.calendar', '.ics', '.ical'
        }
        document_mime_types = {
            'application/pdf',
            'application/msword',
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'application/vnd.openxmlformats-officedocument.presentationml.presentation',
            'application/vnd.ms-excel',
            'application/epub+zip',
            'text/plain'
        }
        
        # Check by extension
        _, ext = os.path.splitext(filename.lower())
        if ext in document_extensions:
            return True
            
        # Check by content type if provided
        if content_type and content_type in document_mime_types:
            return True
            
        return False
            
    def is_audio_file(self, filename: str, content_type: str = None) -> bool:
        """Check if a file is an audio file based on extension or content type."""
        audio_extensions = {'.webm', '.wav', '.mp3', '.m4a', '.ogg'}
        audio_mime_types = {
            'audio/webm', 'audio/wav', 'audio/mpeg', 'audio/mp4', 'audio/ogg'
        }
        
        # Check by extension
        _, ext = os.path.splitext(filename.lower())
        if ext in audio_extensions:
            return True
            
        # Check by content type if provided
        if content_type and content_type in audio_mime_types:
            return True
            
        return False
    
    def is_safe_file_type(self, content_type: str, filename: str) -> bool:
        """Check if file type is safe to store and serve."""
        dangerous_types = {
            'application/x-executable', 'application/x-sharedlib',
            'application/x-dll', 'application/x-msdownload',
            'application/x-sh', 'application/x-bat', 'application/x-vbs',
            'application/javascript', 'application/x-javascript'
        }
        
        dangerous_extensions = {
            '.exe', '.dll', '.bat', '.cmd', '.vbs', 
            '.ps1', '.jsp', '.asp', '.aspx'
        }
        
        if content_type in dangerous_types:
            return False
        
        _, ext = os.path.splitext(filename.lower())
        if ext in dangerous_extensions:
            return False
        
        return True
    
    @staticmethod
    def _parse_upload_timestamp(value: Any) -> Optional[datetime]:
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone().replace(tzinfo=None)
            return parsed
        except (TypeError, ValueError):
            return None

    @classmethod
    def _upload_metadata_is_recent(cls, info: Dict[str, Any], cutoff_date: datetime) -> bool:
        """Return True when upload metadata records activity inside retention."""
        for field in ("last_accessed", "created_at", "uploaded_at"):
            parsed = cls._parse_upload_timestamp(info.get(field))
            if parsed is None:
                continue
            if parsed >= cutoff_date:
                return True
        return False

    @classmethod
    def _upload_index_keys_for_file(
        cls,
        upload_index: Dict[str, Any],
        upload_id: str,
        file_path: str,
    ) -> list[str]:
        """Find a coherent set of index rows for one physical upload.

        Every related row must agree on ID, canonical path, owner, and a
        non-empty checksum. Each row must also contain the complete lifecycle
        timestamps written for new uploads. Ambiguous or incomplete index
        state cannot authorize destructive cleanup.
        """
        target_path = os.path.normcase(os.path.realpath(file_path))
        matches: list[str] = []
        owners: set[str] = set()
        checksums: set[str] = set()
        for key, info in upload_index.items():
            if not isinstance(info, dict):
                continue
            stored_path = info.get("path")
            stored_real_path = (
                os.path.normcase(os.path.realpath(stored_path))
                if isinstance(stored_path, str) and stored_path
                else None
            )
            same_id = info.get("id") == upload_id
            same_path = stored_real_path == target_path
            if not same_id and not same_path:
                continue
            if not same_id or not same_path:
                logger.warning(
                    "Skipping ambiguous cleanup candidate %s: related row has id=%r path=%r",
                    file_path,
                    info.get("id"),
                    stored_path,
                )
                return []

            owner = info.get("owner")
            if not isinstance(owner, str) or not owner.strip():
                logger.warning(
                    "Skipping incomplete cleanup candidate %s: matching row has no owner",
                    file_path,
                )
                return []

            row_checksums = {
                str(info.get(field)).strip().lower()
                for field in ("hash", "checksum_sha256")
                if info.get(field) is not None and str(info.get(field)).strip()
            }
            if not row_checksums:
                logger.warning(
                    "Skipping incomplete cleanup candidate %s: matching row has no checksum",
                    file_path,
                )
                return []
            if len(row_checksums) != 1:
                logger.warning(
                    "Skipping ambiguous cleanup candidate %s: matching row has conflicting checksums",
                    file_path,
                )
                return []

            lifecycle_fields = ("uploaded_at", "created_at", "last_accessed")
            if any(
                cls._parse_upload_timestamp(info.get(field)) is None
                for field in lifecycle_fields
            ):
                logger.warning(
                    "Skipping incomplete cleanup candidate %s: matching row lacks lifecycle timestamps",
                    file_path,
                )
                return []

            matches.append(key)
            owners.add(owner)
            checksums.update(row_checksums)

        if len(owners) > 1 or len(checksums) > 1:
            logger.warning(
                "Skipping ambiguous cleanup candidate %s: matching rows disagree on owner or checksum",
                file_path,
            )
            return []
        return matches

    def cleanup_old_uploads(
        self,
        referenced_upload_ids: Optional[set[str]] = None,
        referenced_upload_hashes: Optional[set[str]] = None,
    ):
        """Remove expired uploads proven unreferenced by a complete snapshot.

        ``None`` means reference discovery was not completed, so cleanup fails
        closed and removes nothing. The admin route supplies both sets after
        scanning persisted chats, documents, and gallery records.
        """
        if referenced_upload_ids is None or referenced_upload_hashes is None:
            logger.warning("Upload cleanup skipped: persisted reference snapshot unavailable")
            return 0

        try:
            cleanup_started_at = datetime.now()
            cutoff_date = cleanup_started_at - timedelta(days=self.cleanup_days)
            cleaned_count = 0

            referenced_ids = {str(value) for value in referenced_upload_ids}
            referenced_hashes = {str(value) for value in referenced_upload_hashes}
            uploads_db_path = os.path.join(self.upload_dir, "uploads.json")

            # Keep index mutation and file removal serialized with upload writes.
            # Each row removal is atomically persisted before the bytes are
            # deleted; if deletion fails, the previous index is restored.
            with self._index_transaction():
                current_index = dict(self._load_upload_index(fail_on_error=True))

                for root, dirs, files in os.walk(self.upload_dir, followlinks=False):
                    is_junction = getattr(os.path, "isjunction", lambda _path: False)
                    dirs[:] = [
                        directory
                        for directory in dirs
                        if not os.path.islink(os.path.join(root, directory))
                        and not is_junction(os.path.join(root, directory))
                    ]
                    if root == self.upload_dir:
                        continue
                    if not self._inside_upload_dir(root):
                        dirs[:] = []
                        continue

                    path_parts = root.split(os.sep)
                    if len(path_parts) < 4:
                        continue
                    try:
                        dir_date = datetime(int(path_parts[-3]), int(path_parts[-2]), int(path_parts[-1]))
                    except (ValueError, IndexError):
                        continue
                    if dir_date >= cutoff_date:
                        continue

                    for file in files:
                        # Reference discovery only understands canonical upload
                        # IDs; unknown files fail closed instead of being swept.
                        if not self.validate_upload_id(file):
                            continue

                        file_path = os.path.join(root, file)
                        if not self._inside_upload_dir(file_path):
                            logger.warning(
                                "Skipping cleanup candidate outside upload directory: %s",
                                file_path,
                            )
                            continue
                        matching_keys = self._upload_index_keys_for_file(
                            current_index,
                            file,
                            file_path,
                        )
                        matching_rows = [
                            current_index[key]
                            for key in matching_keys
                            if isinstance(current_index.get(key), dict)
                        ]

                        # Files without authoritative live index rows are not
                        # eligible for destructive cleanup. Reference hashes,
                        # recency, and ownership cannot be proven for them.
                        if not matching_rows:
                            continue

                        is_referenced = file in referenced_ids or any(
                            str(info.get("id") or "") in referenced_ids
                            or str(info.get("hash") or "") in referenced_hashes
                            or str(info.get("checksum_sha256") or "") in referenced_hashes
                            for info in matching_rows
                        )
                        metadata_is_recent = any(
                            self._upload_metadata_is_recent(info, cutoff_date)
                            for info in matching_rows
                        )
                        if is_referenced or metadata_is_recent:
                            continue

                        reduced_index = {
                            key: value
                            for key, value in current_index.items()
                            if key not in matching_keys
                        }
                        if matching_keys:
                            try:
                                self._atomic_write_json(
                                    uploads_db_path,
                                    reduced_index,
                                    sync_backup=True,
                                )
                            except Exception as e:
                                try:
                                    self._atomic_write_json(
                                        uploads_db_path,
                                        current_index,
                                        sync_backup=True,
                                    )
                                except Exception:
                                    logger.exception(
                                        "Failed to restore upload indexes after reconciliation failed for %s",
                                        file_path,
                                    )
                                    raise UploadCleanupSafetyError(
                                        "upload index rollback failed before file removal"
                                    ) from e
                                logger.warning(
                                    "Failed to reconcile upload index before removing %s: %s",
                                    file_path,
                                    e,
                                )
                                continue

                        try:
                            os.remove(file_path)
                        except FileNotFoundError:
                            # The bytes are already absent. Keep the reduced
                            # lifecycle index instead of recreating a stale row.
                            current_index = reduced_index
                            logger.info(
                                "Reconciled missing expired upload from index: %s",
                                file_path,
                            )
                            continue
                        except Exception as e:
                            if matching_keys:
                                try:
                                    self._atomic_write_json(
                                        uploads_db_path,
                                        current_index,
                                        sync_backup=True,
                                    )
                                except Exception:
                                    logger.exception(
                                        "Failed to restore upload index after removal failed for %s",
                                        file_path,
                                    )
                                    raise UploadCleanupSafetyError(
                                        "upload index rollback failed after file removal was refused"
                                    ) from e
                            logger.warning(f"Failed to remove {file_path}: {e}")
                            continue

                        current_index = reduced_index
                        cleaned_count += 1
                        logger.info(f"Cleaned up old unreferenced upload: {file_path}")

                    try:
                        if not os.listdir(root):
                            os.rmdir(root)
                            logger.info(f"Removed empty upload directory: {root}")
                    except Exception as e:
                        logger.warning(f"Failed to inspect/remove directory {root}: {e}")

            logger.info(f"Upload cleanup completed: {cleaned_count} files removed")
            return cleaned_count
        except Exception as e:
            logger.error(f"Upload cleanup failed: {e}")
            raise UploadCleanupSafetyError("upload cleanup safety checks failed") from e
    
    def validate_upload_id(self, upload_id: str) -> bool:
        """Validate that the upload ID matches the expected pattern."""
        return is_valid_upload_id(upload_id)

    def _inside_upload_dir(self, path: str) -> bool:
        """Check if path is inside the upload directory."""
        return is_inside(self.upload_dir, path)

    def _atomic_write_json(
        self,
        path: str,
        data: dict,
        *,
        sync_backup: bool = False,
        backup_previous: bool = True,
    ) -> None:
        """Write `data` to `path` atomically: write to a temp file in the
        same directory, then `os.replace` onto the target. The kernel
        guarantees `os.replace` is atomic on POSIX, so a reader either
        sees the old contents or the new contents, never a half-written
        file. Normally `.bak` retains the previous good state. Destructive
        lifecycle transitions use ``sync_backup=True`` so recovery cannot
        resurrect metadata for bytes that were deliberately removed.
        """
        directory = os.path.dirname(path) or "."

        def _replace_json(target: str) -> None:
            fd, tmp = tempfile.mkstemp(
                prefix=".uploads-",
                suffix=".tmp",
                dir=directory,
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, target)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

        if sync_backup:
            _replace_json(path + ".bak")
        elif backup_previous and os.path.exists(path):
            try:
                shutil.copy2(path, path + ".bak")
            except OSError:
                pass

        _replace_json(path)
        # Update cache if this is the main index
        if path.endswith("uploads.json"):
            self._index_cache = data
            self._index_signature = self._upload_index_signature(
                (path, path + ".bak")
            )

    @staticmethod
    def _upload_index_signature(
        paths: tuple[str, ...],
    ) -> Optional[UploadIndexSignature]:
        """Return file identities strong enough to validate the index cache.

        Modification time alone is insufficient: a torn write can change a
        file without receiving a strictly newer timestamp on some filesystems.
        Size, inode, and nanosecond change times make those mutations visible
        while preserving the cache fast path for unchanged files.
        """
        signature: list[UploadIndexFileSignature] = []
        for candidate in paths:
            try:
                stat_result = os.stat(candidate)
            except FileNotFoundError:
                signature.append((candidate, None, None, None, None, None))
                continue
            except OSError:
                return None
            signature.append(
                (
                    candidate,
                    stat_result.st_dev,
                    stat_result.st_ino,
                    stat_result.st_size,
                    stat_result.st_mtime_ns,
                    stat_result.st_ctime_ns,
                )
            )
        return tuple(signature)

    def _load_upload_index(self, *, fail_on_error: bool = False) -> Dict[str, Any]:
        """Load the upload index from disk/cache. Uses file-identity validation
        to avoid redundant parsing on hot paths without missing same-timestamp
        mutations. When ``fail_on_error`` is true, a missing, malformed, or
        unreadable live index raises so destructive callers cannot mistake
        corruption for an empty store.
        """
        uploads_db_path = os.path.join(self.upload_dir, "uploads.json")
        candidates = (uploads_db_path, uploads_db_path + ".bak")
        for _attempt in range(3):
            signature = self._upload_index_signature(candidates)
            if fail_on_error:
                # A backup is intentionally the previous snapshot. It is useful for
                # non-destructive reads, but cannot authorize deletion when the live
                # index is missing or corrupt.
                if not os.path.exists(uploads_db_path):
                    raise ValueError("live uploads database is missing")
                existing_candidates = [uploads_db_path]
            else:
                existing_candidates = [
                    path for path in candidates if os.path.exists(path)
                ]
            if not existing_candidates:
                self._index_cache = {}
                self._index_signature = signature
                return {}

            # Check cache validity
            if (
                not fail_on_error
                and signature is not None
                and self._index_cache is not None
                and signature == self._index_signature
            ):
                return self._index_cache

            # Try the live file first, fall back to the .bak sibling if the
            # live file is truncated/corrupted. A candidate parsed from an old
            # inode is accepted only when the whole index signature stays
            # stable through the read; otherwise retry so the cache cannot pair
            # stale data with a fresh replacement signature.
            index_changed_during_read = False
            for candidate in existing_candidates:
                try:
                    with open(candidate, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    verified_signature = self._upload_index_signature(candidates)
                    if (
                        signature is not None
                        and verified_signature is not None
                        and verified_signature != signature
                    ):
                        index_changed_during_read = True
                        break
                    if isinstance(data, dict):
                        self._index_cache = data
                        self._index_signature = verified_signature
                        return data
                except Exception as e:
                    logger.warning(f"Failed to read uploads database ({candidate}): {e}")
                    verified_signature = self._upload_index_signature(candidates)
                    if (
                        signature is not None
                        and verified_signature is not None
                        and verified_signature != signature
                    ):
                        index_changed_during_read = True
                        break
                    continue
            if index_changed_during_read:
                continue
            break

        if fail_on_error:
            raise ValueError("live uploads database is unreadable")
        self._index_cache = {}
        self._index_signature = self._upload_index_signature(candidates)
        return {}

    def get_upload_info(self, upload_id: str) -> Optional[Dict[str, Any]]:
        """Return the uploads.json metadata row for an upload ID, if present."""
        if not self.validate_upload_id(upload_id):
            return None
        for info in self._load_upload_index().values():
            if isinstance(info, dict) and info.get("id") == upload_id:
                return dict(info)
        return None

    def reserve_upload(
        self,
        upload_id: str,
        *,
        owner: Optional[str],
        auth_manager: Any = None,
        allow_admin: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Owner-check and reserve an indexed upload against cleanup.

        The live index lookup, ownership/path validation, and access touch all
        occur under the cleanup lock. A durable-reference writer must not
        commit when this returns ``None``.
        """
        if not self.validate_upload_id(upload_id):
            return None

        auth_configured = bool(auth_manager and getattr(auth_manager, "is_configured", False))
        if auth_configured and not owner:
            return None

        uploads_db_path = os.path.join(self.upload_dir, "uploads.json")
        with self._index_transaction():
            try:
                current = dict(self._load_upload_index(fail_on_error=True))
            except Exception:
                logger.warning("Cannot reserve upload %s without a valid live index", upload_id)
                return None
            matching_keys = [
                key
                for key, info in current.items()
                if isinstance(info, dict) and info.get("id") == upload_id
            ]
            if not matching_keys:
                return None

            matching_rows = [dict(current[key]) for key in matching_keys]
            row_owners = {
                str(row.get("owner")) if row.get("owner") is not None else None
                for row in matching_rows
            }
            row_hashes = {
                str(row.get("hash") or row.get("checksum_sha256"))
                for row in matching_rows
                if row.get("hash") or row.get("checksum_sha256")
            }
            if len(row_owners) != 1 or len(row_hashes) > 1:
                logger.warning(
                    "Cannot reserve ambiguous upload index rows for %s",
                    upload_id,
                )
                return None

            is_admin = False
            if allow_admin and owner and auth_manager and hasattr(auth_manager, "is_admin"):
                try:
                    is_admin = bool(auth_manager.is_admin(owner))
                except Exception:
                    is_admin = False

            now = datetime.now()
            current_info = matching_rows[0]
            # Without sign-in there is one operator, who reaches every upload,
            # as in the upload routes. A chat and its files can then be stored
            # under different owners: the startup sweep claims only the chat.
            if not auth_disabled():
                if owner and not is_admin and current_info.get("owner") != owner:
                    return None
                if not owner and current_info.get("owner") is not None:
                    return None

            existing_paths: set[str] = set()
            for row in matching_rows:
                stored_path = row.get("path")
                if not stored_path:
                    continue
                if not self._inside_upload_dir(stored_path):
                    logger.warning(
                        "Cannot reserve upload %s with an out-of-root index path",
                        upload_id,
                    )
                    return None
                if os.path.isfile(stored_path):
                    if os.path.basename(stored_path) != upload_id:
                        return None
                    existing_paths.add(os.path.normcase(os.path.realpath(stored_path)))
            if len(existing_paths) > 1:
                logger.warning("Cannot reserve upload %s with multiple indexed paths", upload_id)
                return None
            path = next(iter(existing_paths), None) or self._find_upload_path(upload_id)
            if not path or not os.path.isfile(path) or not self._inside_upload_dir(path):
                return None

            last_accessed = self._parse_upload_timestamp(current_info.get("last_accessed"))
            path_changed = current_info.get("path") != path
            needs_write = (
                path_changed
                or last_accessed is None
                or last_accessed < now - timedelta(minutes=5)
            )
            if needs_write:
                accessed_at = now.isoformat()
                updated_index = dict(current)
                for key in matching_keys:
                    updated = dict(updated_index[key])
                    updated["path"] = path
                    updated["last_accessed"] = accessed_at
                    updated_index[key] = updated
                try:
                    self._atomic_write_json(
                        uploads_db_path,
                        updated_index,
                        sync_backup=True,
                    )
                except Exception:
                    try:
                        self._atomic_write_json(
                            uploads_db_path,
                            current,
                            sync_backup=True,
                        )
                    except Exception:
                        logger.exception(
                            "Failed to restore upload indexes after reservation failed for %s",
                            upload_id,
                        )
                    logger.exception("Failed to reserve upload %s against cleanup", upload_id)
                    return None
                current_info = dict(updated_index[matching_keys[0]])

            resolved = dict(current_info)
            resolved.setdefault("id", upload_id)
            resolved["path"] = path
            resolved.setdefault("name", os.path.basename(path))
            resolved.setdefault("original_name", resolved["name"])
            resolved.setdefault("mime", mimetypes.guess_type(path)[0] or "application/octet-stream")
            if resolved.get("hash") and not resolved.get("checksum_sha256"):
                resolved["checksum_sha256"] = resolved["hash"]
            if resolved.get("uploaded_at") and not resolved.get("created_at"):
                resolved["created_at"] = resolved["uploaded_at"]
            return resolved

    def _renamed_upload_index_key(self, key: str, info: Dict[str, Any], old_owner: str, new_owner: str) -> str:
        """Return the storage key to use after renaming an owned upload row.

        Harden against usernames with colons by using the explicit metadata
        fields instead of trying to parse the key string.
        """
        file_hash = info.get("hash")
        if file_hash:
            return f"{new_owner}:{file_hash}"

        # Fallback for rows without an explicit hash (should not happen in modern Odysseus)
        if isinstance(key, str) and ":" in key:
            # Join all but the last part if there are multiple colons
            parts = key.rsplit(":", 1)
            if len(parts) == 2:
                owner_part, rest = parts[0], parts[1]
                if owner_part.strip().lower() == old_owner.strip().lower():
                    return f"{new_owner}:{rest}"
        return key

    def _unique_upload_index_key(self, base_key: str, used_keys: set, reserved_keys: set, info: Dict[str, Any]) -> str:
        """Choose a deterministic collision key without overwriting an existing row."""
        if base_key not in used_keys and base_key not in reserved_keys:
            return base_key

        upload_id = str(info.get("id") or "renamed").strip() or "renamed"
        candidate = f"{base_key}:{upload_id}"
        if candidate not in used_keys and candidate not in reserved_keys:
            return candidate

        index = 2
        while True:
            candidate = f"{base_key}:{upload_id}:{index}"
            if candidate not in used_keys and candidate not in reserved_keys:
                return candidate
            index += 1

    def rename_owner(self, old_owner: str, new_owner: str) -> int:
        """Rename upload metadata ownership from old_owner to new_owner.

        Upload rows are keyed by owner-qualified hashes for dedupe and also
        carry an `owner` field for access checks. Both must move together when
        usernames change.
        """
        old_owner_normalized = str(old_owner or "").strip().lower()
        new_owner = str(new_owner or "").strip()
        if not old_owner_normalized or not new_owner:
            return 0
        if old_owner_normalized == new_owner.lower():
            return 0

        uploads_db_path = os.path.join(self.upload_dir, "uploads.json")
        with self._index_transaction():
            current = self._load_upload_index()
            if not current:
                return 0

            updated = {}
            renamed = 0
            original_keys = set(current.keys())

            for key, info in current.items():
                new_key = key
                new_info = info
                if isinstance(info, dict) and str(info.get("owner", "")).strip().lower() == old_owner_normalized:
                    new_info = dict(info)
                    new_info["owner"] = new_owner
                    base_key = self._renamed_upload_index_key(key, new_info, old_owner_normalized, new_owner)
                    new_key = self._unique_upload_index_key(
                        base_key,
                        set(updated.keys()),
                        original_keys - {key},
                        new_info,
                    )
                    if new_key != base_key:
                        logger.warning(
                            "Upload owner rename key collision for %s -> %s at %s; preserving row as %s",
                            old_owner_normalized,
                            new_owner,
                            base_key,
                            new_key,
                        )
                    renamed += 1
                updated[new_key] = new_info

            if renamed:
                self._atomic_write_json(uploads_db_path, updated, sync_backup=True)
            return renamed

    @contextlib.contextmanager
    def _cross_process_index_lock(self):
        """Serialize uploads.json read-modify-write across processes."""
        os.makedirs(self.upload_dir, exist_ok=True)
        lock_path = os.path.join(self.upload_dir, ".uploads.json.lock")
        with open(lock_path, "a+b") as handle:
            if os.name == "nt":
                import msvcrt
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                from core.atomic_io import lock_windows_first_byte
                lock_windows_first_byte(handle.fileno())
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)

    @contextlib.contextmanager
    def _index_transaction(self):
        """Serialize uploads.json read-modify-write across threads and processes."""
        with self._index_lock:
            with self._cross_process_index_lock():
                yield

    @contextlib.contextmanager
    def deletion_reference_guard(self, owner):
        """Hold the owner fence through SQL deletion, reference scan and unlink."""
        target = str(owner or "").strip().lower()
        active = getattr(self._deletion_guard_state, "owners", set())
        if target in active:
            yield
            return
        with owner_reference_lock(self.upload_dir, target, exclusive=True):
            self._deletion_guard_state.owners = active | {target}
            try:
                yield
            finally:
                self._deletion_guard_state.owners = active

    def _read_deletion_indexes(self):
        live_path = os.path.join(self.upload_dir, "uploads.json")
        backup_path = live_path + ".bak"
        present = set()
        for path in (live_path, backup_path):
            try:
                status = os.lstat(path)
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(status.st_mode)
                    or bool(getattr(status, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))):
                raise UploadCleanupSafetyError("upload index is not a regular file; operator recovery required")
            present.add(path)
        live = self._load_upload_index(fail_on_error=True) if live_path in present else None
        backup = None
        if backup_path in present:
            with open(backup_path, "r", encoding="utf-8") as fh:
                backup = json.load(fh)
            if not isinstance(backup, dict):
                raise UploadCleanupSafetyError("uploads backup database root must be a JSON object")
        # Never mutate the in-memory read cache before a durable write.
        def copy_rows(index):
            if index is None:
                return None
            if any(not isinstance(value, dict) for value in index.values()):
                raise UploadCleanupSafetyError("upload index contains an unclassified record")
            return {key: dict(value) for key, value in index.items()}
        return live_path, backup_path, copy_rows(live), copy_rows(backup)

    def _purgeable_owner_files(
        self, removed_rows, surviving_rows, referenced_upload_ids, referenced_upload_hashes,
    ) -> list[str]:
        """Resolve exclusive files before unlinking any of them.

        Mutate only the working index copies, recording repaired paths or a
        restricted recovery reason. The caller persists these before unlink.
        """
        surviving_ids = {
            str(info.get("id") or "").lower() for info in surviving_rows if info.get("id")
        }
        surviving_paths = set()
        for info in surviving_rows:
            stored = info.get("path")
            if isinstance(stored, str) and stored:
                surviving_paths.add(os.path.normcase(os.path.abspath(stored)))
                surviving_paths.add(os.path.normcase(os.path.realpath(stored)))

        ref_ids = {str(value).lower() for value in referenced_upload_ids}
        ref_hashes = {str(value).lower() for value in referenced_upload_hashes}
        resolver = DeletionPaths(self.upload_dir)
        candidates = []
        for info, backup_only in removed_rows:
            upload_id = str(info.get("id") or "").lower()
            stored = info.get("path")
            if upload_id in surviving_ids or upload_id in ref_ids:
                continue
            if any(info.get(field) and str(info[field]).lower() in ref_hashes
                   for field in ("hash", "checksum_sha256")):
                continue
            if isinstance(stored, str) and stored:
                if os.path.normcase(os.path.abspath(stored)) in surviving_paths:
                    continue
                if not os.path.islink(stored) and os.path.normcase(os.path.realpath(stored)) in surviving_paths:
                    continue
            try:
                candidate, repaired = resolver.resolve(info, verify_checksum=backup_only)
            except UploadCleanupSafetyError as exc:
                info["cleanup_recovery"] = {"status": "operator_action_required", "reason": str(exc)}
                raise
            if repaired:
                info["path"] = repaired
            if candidate is None:
                continue
            if (os.path.normcase(candidate) in surviving_paths
                    or (not os.path.islink(candidate)
                        and os.path.normcase(os.path.realpath(candidate)) in surviving_paths)):
                continue
            if candidate not in candidates:
                candidates.append(candidate)
        return candidates

    def _unlink_purged_files(self, paths: list[str]) -> None:
        """Unlink only confined entries, retaining index evidence on failure."""
        for path in paths:
            unlink_confined_upload(self.upload_dir, path)

    def _deletion_journal_path(self, owner):
        directory = os.path.join(self.upload_dir, ".deletion-recovery")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        status = os.lstat(directory)
        if (not stat.S_ISDIR(status.st_mode)
                or bool(getattr(status, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
                or (os.name == "posix" and stat.S_IMODE(status.st_mode) & 0o077)):
            raise UploadCleanupSafetyError("upload deletion recovery directory is unsafe")
        return os.path.join(directory, hashlib.sha256(owner.encode("utf-8")).hexdigest() + ".json")

    def purge_owner_entries(
        self,
        owner: str,
        *,
        referenced_upload_ids: Optional[set[str]] = None,
        referenced_upload_hashes: Optional[set[str]] = None,
        reference_collector=None,
    ) -> int:
        """Purge indexed owner obligations while preserving shared bytes.

        Production passes a collector, called only when owner obligations
        exist. The owner fence spans discovery and unlink; SQL scanning never
        holds the index lock. The route also holds this fence across account
        revocation and SQL deletion. Explicit snapshots remain supported for
        isolated callers; without either, only metadata is removed as before.

        A restricted journal preserves both live and backup-only obligations
        before the index lock is released, including across restart, path
        repair, and unrelated index writes. It is removed only after unlink
        and index persistence succeed.
        """
        target = str(owner or "").strip().lower()
        if not target:
            return 0
        if reference_collector is not None and (
            referenced_upload_ids is not None or referenced_upload_hashes is not None
        ):
            raise ValueError("Supply a reference collector or explicit snapshot, not both")

        def owned(row):
            return str(row.get("owner") or "").strip().lower() == target

        def identity(row, path=None):
            # JSON encoding also handles malformed historical metadata without
            # hashing arbitrary dict/list values or losing diagnostic evidence.
            return json.dumps([row.get("id"), row.get("path") if path is None else path,
                               row.get("hash"), row.get("checksum_sha256")], sort_keys=True)

        def merge_obligations(entries, live, backup):
            known = {}
            for entry in entries:
                row = entry["row"]
                known[identity(row)] = entry
                known[identity(row, entry["original_path"])] = entry
            authoritative = {identity(row) for row in (live or {}).values() if owned(row)}
            for index in (live, backup):
                for row in (index or {}).values():
                    if not owned(row):
                        continue
                    key = identity(row)
                    backup_only = key not in authoritative
                    if key in known:
                        if not backup_only:
                            known[key]["backup_only"] = False
                        continue
                    entry = {"row": dict(row), "original_path": row.get("path"), "backup_only": backup_only}
                    entries.append(entry)
                    known[key] = entry

        def sync_directory(path):
            if os.name == "posix":
                fd = os.open(os.path.realpath(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)

        def write_journal(path, entries):
            self._atomic_write_json(path, {"version": 1, "owner": target, "obligations": entries},
                                    backup_previous=False)
            sync_directory(os.path.dirname(path))
            sync_directory(self.upload_dir)

        wants_unlink = reference_collector is not None or (
            referenced_upload_ids is not None and referenced_upload_hashes is not None
        )
        with self.deletion_reference_guard(target):
            with self._index_transaction():
                live_path, backup_path, live, backup = self._read_deletion_indexes()
                journal_path = self._deletion_journal_path(target)
                entries = []
                try:
                    status = os.lstat(journal_path)
                except FileNotFoundError:
                    status = None
                if status is not None:
                    if (not stat.S_ISREG(status.st_mode)
                            or bool(getattr(status, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
                            or (os.name == "posix" and stat.S_IMODE(status.st_mode) & 0o077)):
                        raise UploadCleanupSafetyError("upload deletion recovery journal is unsafe")
                    with open(journal_path, "r", encoding="utf-8") as fh:
                        journal = json.load(fh)
                    if (not isinstance(journal, dict) or journal.get("version") != 1
                            or journal.get("owner") != target or not isinstance(journal.get("obligations"), list)):
                        raise UploadCleanupSafetyError("invalid upload deletion recovery journal")
                    entries = journal["obligations"]
                    if any(not isinstance(e, dict) or not isinstance(e.get("row"), dict)
                           or not owned(e["row"]) or "original_path" not in e
                           or not isinstance(e.get("backup_only"), bool) for e in entries):
                        raise UploadCleanupSafetyError("invalid upload deletion recovery obligation")
                    if not wants_unlink:
                        raise UploadCleanupSafetyError("pending deletion requires a reference snapshot")
                merge_obligations(entries, live, backup)
                if not entries:
                    return 0
                if wants_unlink:
                    write_journal(journal_path, entries)
                else:
                    # Compatibility for metadata-only callers. Never use
                    # this mode for account deletion or a pending journal.
                    removed = sum(owned(row) for row in (live if live is not None else backup).values())
                    if live is not None:
                        self._atomic_write_json(live_path, {k: v for k, v in live.items() if not owned(v)},
                                                sync_backup=True)
                    elif backup is not None:
                        self._atomic_write_json(backup_path, {k: v for k, v in backup.items() if not owned(v)},
                                                backup_previous=False)
                        self._index_cache = None
                        self._index_signature = None
                    return removed

            if reference_collector is not None:
                referenced_upload_ids, referenced_upload_hashes = reference_collector()
                if referenced_upload_ids is None or referenced_upload_hashes is None:
                    raise UploadCleanupSafetyError("persisted upload reference snapshot is incomplete")

            # Reload under the index lock. An unrelated owner may have
            # replaced the backup during the scan; journal entries survive it.
            with self._index_transaction():
                live_path, backup_path, live, backup = self._read_deletion_indexes()
                merge_obligations(entries, live, backup)
                surviving = [row for index in (live, backup) for row in (index or {}).values() if not owned(row)]
                try:
                    paths = self._purgeable_owner_files(
                        [(entry["row"], entry["backup_only"]) for entry in entries],
                        surviving, referenced_upload_ids, referenced_upload_hashes,
                    )
                except UploadCleanupSafetyError:
                    write_journal(journal_path, entries)
                    raise
                # A crash after unlinking a relocated file must retry against
                # the repaired, confined path, not its old mount.
                write_journal(journal_path, entries)
                self._unlink_purged_files(paths)

                if live is not None:
                    new_live = {key: row for key, row in live.items() if not owned(row)}
                    self._atomic_write_json(live_path, new_live, sync_backup=True)
                elif backup is not None:
                    new_backup = {key: row for key, row in backup.items() if not owned(row)}
                    self._atomic_write_json(backup_path, new_backup, backup_previous=False)
                    self._index_cache = None
                    self._index_signature = None
                sync_directory(self.upload_dir)
                os.unlink(journal_path)
                sync_directory(os.path.dirname(journal_path))
                return len(entries)


    def _find_upload_path(self, upload_id: str) -> Optional[str]:
        """Find an upload file by ID while staying inside upload_dir."""
        if not self.validate_upload_id(upload_id):
            return None

        def confined_file(path: str) -> Optional[str]:
            try:
                real_path = confine(self.upload_dir, path, allow_root=False)
            except (ValueError, OSError):
                return None
            return real_path if os.path.isfile(real_path) else None

        candidates: list[str] = []
        direct = confined_file(upload_id)
        if direct:
            candidates.append(direct)

        base_depth = os.path.normpath(self.upload_dir).count(os.sep)
        for root, dirs, files in os.walk(self.upload_dir, followlinks=False):
            is_junction = getattr(os.path, "isjunction", lambda _path: False)
            depth = os.path.normpath(root).count(os.sep) - base_depth
            if depth >= 3:
                dirs[:] = []
            else:
                dirs[:] = [
                    directory
                    for directory in dirs
                    if not directory.startswith(".")
                    and not os.path.islink(os.path.join(root, directory))
                    and not is_junction(os.path.join(root, directory))
                ]
            if upload_id in files:
                real_path = confined_file(os.path.join(root, upload_id))
                if real_path and real_path not in candidates:
                    candidates.append(real_path)
                    if len(candidates) > 1:
                        logger.warning(
                            "Upload ID %s resolves to multiple physical files",
                            upload_id,
                        )
                        return None
        return candidates[0] if candidates else None

    def resolve_upload(
        self,
        upload_id: str,
        owner: Optional[str] = None,
        auth_manager: Any = None,
        allow_admin: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Resolve and reserve an upload only if the caller may read it.

        This is the owner-aware lookup used by internal processors. Public
        download routes already perform owner checks; chat/document paths must
        do the same before reading file bytes server-side. Reservation shares
        cleanup's lifecycle lock and prevents a newly persisted reference from
        racing final deletion.
        """
        return self.reserve_upload(
            upload_id,
            owner=owner,
            auth_manager=auth_manager,
            allow_admin=allow_admin,
        )
    
    def cleanup_rate_limits(self):
        """Remove stale entries from upload_rate_log."""
        now = time.time()
        removed_ips = 0
        removed_timestamps = 0
        
        with self._upload_rate_lock:
            ips_to_delete = []
            for ip, timestamps in list(self.upload_rate_log.items()):
                new_ts = [t for t in timestamps if now - t < self.upload_rate_window]
                removed = len(timestamps) - len(new_ts)
                removed_timestamps += removed
                if new_ts:
                    self.upload_rate_log[ip] = new_ts
                else:
                    ips_to_delete.append(ip)
            
            for ip in ips_to_delete:
                del self.upload_rate_log[ip]
                removed_ips += 1
            
            if len(self.upload_rate_log) > self._upload_rate_max_entries:
                sorted_ips = sorted(
                    self.upload_rate_log.items(),
                    key=lambda item: max(item[1]) if item[1] else 0,
                    reverse=True
                )
                keep = dict(sorted_ips[:self._upload_rate_max_entries])
                dropped = len(self.upload_rate_log) - len(keep)
                self.upload_rate_log = keep
                logger.info(f"Rate-limit dict size exceeded. Dropped {dropped} oldest IP entries.")
        
        logger.info(f"Rate-limit cleanup: removed {removed_ips} IPs, {removed_timestamps} timestamps.")
    
    def get_upload_stats(self) -> Dict[str, Any]:
        """Get statistics about uploaded files."""
        try:
            total_files = 0
            total_size = 0
            file_types = {}
            
            files = self._load_upload_index()
            if files:
                total_files = len(files)
                for file_info in files.values():
                    total_size += file_info.get("size", 0)
                    mime = file_info.get("mime", "unknown")
                    file_types[mime] = file_types.get(mime, 0) + 1
            
            return {
                "total_files": total_files,
                "total_size": total_size,
                "total_size_mb": round(total_size / (1024 * 1024), 2),
                "file_types": file_types,
                "cleanup_days": self.cleanup_days
            }
        except Exception as e:
            logger.error(f"Failed to get upload stats: {e}")
            return {"error": str(e)}
    
    @contextlib.contextmanager
    def synchronous_upload_scope(self, owner):
        """Fence a synchronous upload and its derived DB writes.

        Reentrant only inside this worker's synchronous call chain. SQL
        transaction leases are separate and must not use this thread-local
        scope across asynchronous suspension.
        """
        target = str(owner or "").strip().lower()
        active = getattr(self._upload_guard_state, "owners", set())
        if target in active:
            yield
            return
        with owner_reference_lock(self.upload_dir, owner, exclusive=False):
            self._upload_guard_state.owners = active | {target}
            try:
                yield
            finally:
                self._upload_guard_state.owners = active

    @contextlib.contextmanager
    def upload_slot(self, client_ip: str):
        """Hold one of the few uploads that an address may have running at the same time."""
        with self._upload_rate_lock:
            running = self._running_uploads.get(client_ip, 0)
            if running >= self.max_concurrent_uploads:
                raise HTTPException(429, f"Maximum concurrent uploads ({self.max_concurrent_uploads}) exceeded")
            self._running_uploads[client_ip] = running + 1
        try:
            yield
        finally:
            with self._upload_rate_lock:
                self._running_uploads[client_ip] -= 1
                if not self._running_uploads[client_ip]:
                    del self._running_uploads[client_ip]

    def save_upload(self, u: UploadFile, client_ip: str, owner: str = None) -> dict:
        """Save uploaded bytes and index together under the reference fence."""
        try:
            with self.synchronous_upload_scope(owner):
                return self._save_upload(u, client_ip, owner)
        except UploadReferenceBusy as exc:
            raise HTTPException(409, "Account upload cleanup in progress; retry later") from exc

    def _save_upload(self, u: UploadFile, client_ip: str, owner: str = None) -> dict:
        """Save uploaded file with enhanced security and organization."""
        # Rate limiting
        now = time.time()
        with self._upload_rate_lock:
            if client_ip not in self.upload_rate_log:
                self.upload_rate_log[client_ip] = []
            
            self.upload_rate_log[client_ip] = [
                timestamp for timestamp in self.upload_rate_log[client_ip]
                if now - timestamp < self.upload_rate_window
            ]
            
            if len(self.upload_rate_log[client_ip]) >= self.upload_rate_limit:
                raise HTTPException(
                    status_code=429,
                    detail="Upload rate limit exceeded. Please try again later."
                )
            
            self.upload_rate_log[client_ip].append(now)
            self._upload_rate_counter += 1
        
        if self._upload_rate_counter % 100 == 0:
            self.cleanup_rate_limits()
        
        # Validate file size
        file_obj = u.file
        file_obj.seek(0, 2)
        file_size = file_obj.tell()
        file_obj.seek(0)
        
        if file_size == 0:
            raise HTTPException(400, "File is empty")
            
        if file_size > self.max_upload_size:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"File size exceeds {format_byte_limit(self.max_upload_size)} limit. "
                    "To allow larger files, set ODYSSEUS_CHAT_UPLOAD_MAX_BYTES (in bytes) and restart Odysseus."
                )
            )
        
        # Get original filename and sanitize it
        original_filename = u.filename or f"upload_{int(time.time())}"
        safe_filename = secure_filename(original_filename)
        
        # Detect content type
        content_type = self.detect_content_type(file_obj, safe_filename)
        
        # Check if file type is safe
        if not self.is_safe_file_type(content_type, safe_filename):
            raise HTTPException(
                status_code=400,
                detail=f"File type not allowed: {content_type}"
            )
        
        # Calculate file hash for deduplication
        file_hash = self.calculate_file_hash(file_obj)
        
        # Check for duplicate files.
        # The duplicate-detection lookup AND the write must both happen
        # under _index_lock: a duplicate upload racing with a new-entry
        # insert must not overwrite a newer snapshot of the index with
        # the stale one read before the insert.
        uploads_db_path = os.path.join(self.upload_dir, "uploads.json")
        existing_file = None
        existing_key = None
        with self._index_lock:
            with self._cross_process_index_lock():
                existing_files = self._load_upload_index()
                stale_keys = []
                for key, info in existing_files.items():
                    if info.get("hash") == file_hash and info.get("owner") == owner:
                        stored_path = info.get("path")
                        if stored_path and os.path.exists(stored_path) and self._inside_upload_dir(stored_path):
                            existing_key = key
                            existing_file = info
                            break
                        stale_keys.append(key)
                if stale_keys:
                    for key in stale_keys:
                        existing_files.pop(key, None)
                    try:
                        self._atomic_write_json(uploads_db_path, existing_files)
                        logger.info("Removed %d stale upload index entries for missing duplicates", len(stale_keys))
                    except Exception as e:
                        logger.warning(f"Failed to remove stale upload index entries: {e}")
        if existing_file:
            logger.info(f"Duplicate file upload detected: {original_filename} -> {existing_file['id']}")

            existing_file["last_accessed"] = datetime.now().isoformat()
            with self._index_lock:
                with self._cross_process_index_lock():
                    try:
                        current = self._load_upload_index()
                        # Re-resolve the key inside the lock: a concurrent
                        # insert can have changed the dict's keys.
                        live_key = existing_key
                        if live_key not in current:
                            for k, v in current.items():
                                if v.get("hash") == file_hash and v.get("owner") == owner:
                                    live_key = k
                                    existing_file = v
                                    break
                        if live_key is None:
                            # No matching entry anymore (e.g. cleaned up between
                            # the outer read and the write). Fall through to the
                            # fresh-insert path below; release the lock first.
                            raise LookupError("upload entry vanished mid-dedupe")
                        existing_file["last_accessed"] = datetime.now().isoformat()
                        existing_file.setdefault("checksum_sha256", file_hash)
                        if existing_file.get("uploaded_at"):
                            existing_file.setdefault("created_at", existing_file["uploaded_at"])
                        current[live_key] = existing_file
                        self._atomic_write_json(uploads_db_path, current)
                    except LookupError:
                        existing_file = None
                    except Exception as e:
                        logger.warning(f"Failed to update uploads database: {e}")

            if existing_file:
                return {
                    "id": existing_file["id"],
                    "path": existing_file["path"],
                    "mime": existing_file["mime"],
                    "size": existing_file["size"],
                    "name": existing_file["original_name"],
                    "hash": file_hash,
                    "checksum_sha256": existing_file.get("checksum_sha256") or file_hash,
                    "uploaded_at": existing_file["uploaded_at"],
                    "created_at": existing_file.get("created_at") or existing_file["uploaded_at"],
                    "owner": existing_file.get("owner"),
                    "width": existing_file.get("width"),
                    "height": existing_file.get("height"),
                    "is_duplicate": True
                }
        
        # Generate unique ID and determine save location
        file_id = _build_upload_id(safe_filename)
        
        # Create date-based directory structure
        upload_dir = self.get_upload_dir()
        file_path = os.path.join(upload_dir, file_id)
        
        # Save the file with restrictive permissions at creation time.
        fd = None
        file_created = False
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = os.open(file_path, flags, 0o600)
            file_created = True
            upload_stream = os.fdopen(fd, "wb")
            fd = None
            with upload_stream as f:
                while chunk := file_obj.read(8192):
                    f.write(chunk)
        except Exception as e:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if file_created:
                try:
                    os.unlink(file_path)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.exception("Failed to remove incomplete upload: %s", file_path)
            raise HTTPException(status_code=500, detail=f"Failed to save file: {str(e)}")
        
        # Create file metadata
        created_at = datetime.now().isoformat()
        file_metadata = {
            "id": file_id,
            "path": file_path,
            "mime": content_type,
            "size": file_size,
            "name": safe_filename,
            "hash": file_hash,
            "checksum_sha256": file_hash,
            "original_name": original_filename,
            "uploaded_at": created_at,
            "created_at": created_at,
            "last_accessed": created_at,
            "client_ip": client_ip,
            "owner": owner,
        }
        # Capture image dimensions (EXIF-rotated) so the chat thumbnail skeleton
        # can size itself to the right aspect ratio before the bytes arrive.
        if content_type.startswith("image/"):
            try:
                from PIL import Image, ImageOps
                with Image.open(file_path) as _im:
                    _im = ImageOps.exif_transpose(_im)
                    file_metadata["width"] = _im.width
                    file_metadata["height"] = _im.height
            except Exception as e:
                logger.warning(f"Failed to read image dimensions for {file_id}: {e}")
        
        # Update uploads database
        with self._index_lock:
            with self._cross_process_index_lock():
                try:
                    current = self._load_upload_index() if os.path.exists(uploads_db_path) else {}
                    storage_key = f"{owner}:{file_hash}" if owner else file_hash
                    current[storage_key] = file_metadata
                    self._atomic_write_json(uploads_db_path, current)
                except Exception as e:
                    logger.warning(f"Failed to update uploads database: {e}")
        
        logger.info(f"File uploaded successfully: {original_filename} ({file_size} bytes)")
        return file_metadata
