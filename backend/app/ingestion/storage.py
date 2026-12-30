"""
Supabase Storage helpers and centralized filename / Storage-path security validation.

Bucket: 'files' (private, created in Step 1 via Supabase Dashboard).
Storage path convention: {workspace_id}/{content_hash}/{filename}

Security guarantees:
  - Fail-closed filename validation (no silent sanitization, truncation, or renaming).
  - Strict component validation for canonical lowercase workspace/file UUIDs,
    64-character lowercase SHA-256 hex digests, and validated CSV/XLSX filenames.
  - Privileged service-role downloads (`fetch_file`) require explicit authorized
    workspace and file metadata and independently verify exact workspace/path
    consistency before invoking `service_client()`; no raw-path download
    fallback exists.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata
from uuid import UUID

from storage3.exceptions import StorageApiError
from storage3.utils import StorageException

from app.core.logging import get_logger
from app.core.supabase_client import service_client

logger = get_logger(__name__)

BUCKET = "files"

ALLOWED_STORAGE_EXTENSIONS: frozenset[str] = frozenset({".csv", ".xlsx"})
EXTENSION_MIME_TYPES: dict[str, str] = {
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
MAX_FILENAME_CHARS = 255
MAX_FILENAME_UTF8_BYTES = 255

_CANONICAL_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_DISALLOWED_UNICODE_CHARS: frozenset[str] = frozenset({"\ufffd", "\ufffe", "\uffff"})


class StoragePathValidationError(ValueError):
    """Raised when filename, content hash, UUID, or Storage path validation fails."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str = "invalid_storage_metadata",
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class StorageObjectExistsError(RuntimeError):
    """Raised when Storage rejects an upload because the target object already exists."""


@dataclass(frozen=True)
class AuthorizedStorageObject:
    """Validated workspace-bound Storage metadata required for privileged access."""

    workspace_id: str
    file_id: str
    content_hash: str
    filename: str
    storage_path: str


def parse_canonical_uuid(value: object) -> str | None:
    """Parse a 36-char hyphenated UUID string or UUID object into canonical lowercase form.

    Returns None for missing, padded, non-hyphenated, or invalid UUID inputs.
    """
    if isinstance(value, UUID):
        return str(value)
    if not isinstance(value, str) or len(value) != 36 or value != value.strip():
        return None
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    canonical = str(parsed)
    if canonical != value.lower():
        return None
    return canonical


def validate_canonical_uuid(value: str | None, *, field: str = "id") -> str:
    """Require an exact 36-character lowercase canonical UUID string."""
    if not isinstance(value, str) or not _CANONICAL_UUID_RE.fullmatch(value):
        raise StoragePathValidationError(
            f"Invalid or missing canonical UUID for {field}.",
            reason_code=f"invalid_{field}",
        )
    return value


def validate_content_hash(content_hash: str | None) -> str:
    """Require a 64-character lowercase SHA-256 hexadecimal digest."""
    if not isinstance(content_hash, str) or not _SHA256_HEX_RE.fullmatch(content_hash):
        raise StoragePathValidationError(
            "Invalid or missing SHA-256 content hash metadata.",
            reason_code="invalid_content_hash",
        )
    return content_hash


def validate_upload_filename_with_ext(filename: str | None) -> tuple[str, str]:
    """Fail-closed validation of a client-provided or stored upload filename.

    Never mutates, trims, normalizes, truncates, or renames the input.

    Returns:
        `(filename, lowercase_ext)` where `lowercase_ext` is `".csv"` or `".xlsx"`.

    Raises:
        StoragePathValidationError: if any filename rule is violated.
    """
    if not isinstance(filename, str) or len(filename) == 0:
        raise StoragePathValidationError(
            "Filename is required.",
            reason_code="empty_filename",
        )

    for ch in filename:
        cat = unicodedata.category(ch)
        if cat == "Cs" or ch in _DISALLOWED_UNICODE_CHARS:
            raise StoragePathValidationError(
                "Filename contains invalid or malformed Unicode.",
                reason_code="malformed_unicode",
            )
        if ord(ch) < 0x20 or ord(ch) == 0x7F or cat in ("Cc", "Cf"):
            raise StoragePathValidationError(
                "Filename contains disallowed control or format characters.",
                reason_code="control_character",
            )

    try:
        utf8_bytes = filename.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise StoragePathValidationError(
            "Filename contains invalid or malformed Unicode.",
            reason_code="malformed_unicode",
        ) from exc

    if filename != filename.strip() or filename[0].isspace() or filename[-1].isspace():
        raise StoragePathValidationError(
            "Filename must not have leading or trailing whitespace.",
            reason_code="surrounding_whitespace",
        )

    if len(filename) > MAX_FILENAME_CHARS or len(utf8_bytes) > MAX_FILENAME_UTF8_BYTES:
        raise StoragePathValidationError(
            "Filename exceeds the maximum length of 255 characters and 255 UTF-8 bytes.",
            reason_code="filename_too_long",
        )

    if "/" in filename or "\\" in filename:
        raise StoragePathValidationError(
            "Filename must not contain path separators.",
            reason_code="path_separator",
        )

    if _WINDOWS_DRIVE_RE.match(filename):
        raise StoragePathValidationError(
            "Filename must not contain a drive prefix or path.",
            reason_code="drive_prefix",
        )

    if "?" in filename or "#" in filename or "%" in filename:
        raise StoragePathValidationError(
            "Filename contains disallowed URL-reserved characters (?, #, or %).",
            reason_code="reserved_url_character",
        )

    if filename in (".", ".."):
        raise StoragePathValidationError(
            "Filename is invalid.",
            reason_code="invalid_stem",
        )

    dot_idx = filename.rfind(".")
    if dot_idx == -1:
        raise StoragePathValidationError(
            "Only CSV and Excel (.xlsx) files are supported.",
            reason_code="unsupported_extension",
        )

    stem = filename[:dot_idx]
    ext = filename[dot_idx:].lower()

    if ext not in ALLOWED_STORAGE_EXTENSIONS:
        raise StoragePathValidationError(
            "Only CSV and Excel (.xlsx) files are supported.",
            reason_code="unsupported_extension",
        )

    if (
        not stem
        or not stem.strip()
        or stem.startswith(".")
        or all(ch == "." for ch in stem)
    ):
        raise StoragePathValidationError(
            "Filename must include a valid name before the file extension.",
            reason_code="invalid_stem",
        )

    return filename, ext


def validate_upload_filename(filename: str | None) -> str:
    """Validate a filename and return it unchanged."""
    validated_name, _ = validate_upload_filename_with_ext(filename)
    return validated_name


def build_storage_path(
    workspace_id: str | None,
    content_hash: str | None,
    filename: str | None,
) -> str:
    """Validate all three components and construct `{workspace_id}/{content_hash}/{filename}`."""
    ws_id = validate_canonical_uuid(workspace_id, field="workspace_id")
    digest = validate_content_hash(content_hash)
    clean_filename = validate_upload_filename(filename)
    return f"{ws_id}/{digest}/{clean_filename}"


def validate_workspace_storage_path(
    workspace_id: str | None,
    storage_path: str | None,
    *,
    expected_content_hash: str | None,
    expected_filename: str | None,
) -> str:
    """Verify `storage_path` matches the exact validated `{workspace_id}/{content_hash}/{filename}`."""
    expected_path = build_storage_path(
        workspace_id,
        expected_content_hash,
        expected_filename,
    )
    if not isinstance(storage_path, str) or storage_path != expected_path:
        raise StoragePathValidationError(
            "Storage path does not match authorized workspace and file metadata.",
            reason_code="storage_path_mismatch",
        )
    return storage_path


def authorize_storage_object(
    *,
    workspace_id: str | None,
    file_id: str | None,
    storage_path: str | None,
    expected_content_hash: str | None,
    expected_filename: str | None,
) -> AuthorizedStorageObject:
    """Validate workspace, file identity, content hash, filename, and Storage path together."""
    ws_id = validate_canonical_uuid(workspace_id, field="workspace_id")
    fid = validate_canonical_uuid(file_id, field="file_id")
    digest = validate_content_hash(expected_content_hash)
    fname = validate_upload_filename(expected_filename)
    validated_path = validate_workspace_storage_path(
        ws_id,
        storage_path,
        expected_content_hash=digest,
        expected_filename=fname,
    )
    return AuthorizedStorageObject(
        workspace_id=ws_id,
        file_id=fid,
        content_hash=digest,
        filename=fname,
        storage_path=validated_path,
    )


def get_canonical_mime_type(filename: str | None) -> str:
    """Return the canonical Storage MIME type for a validated `.csv` or `.xlsx` filename."""
    _, ext = validate_upload_filename_with_ext(filename)
    return EXTENSION_MIME_TYPES[ext]


def _is_storage_collision_error(exc: Exception) -> bool:
    """Return True iff `exc` represents a definitive Storage object-already-exists conflict."""
    if not isinstance(exc, (StorageApiError, StorageException)):
        return False

    status_val = getattr(exc, "status", None)
    if status_val is None:
        status_val = getattr(exc, "status_code", None)
    code_val = str(getattr(exc, "code", "") or "").strip().lower()
    msg_val = str(getattr(exc, "message", "") or "").strip().lower()

    if exc.args and isinstance(exc.args[0], dict):
        payload = exc.args[0]
        if status_val is None:
            status_val = payload.get("statusCode") or payload.get("status")
        if not code_val:
            code_val = str(payload.get("error") or payload.get("code") or "").strip().lower()
        if not msg_val:
            msg_val = str(payload.get("message") or "").strip().lower()

    try:
        status_int = int(status_val) if status_val is not None else None
    except (TypeError, ValueError):
        status_int = None

    if status_int == 409:
        return True
    if code_val in {"duplicate", "resourcealreadyexists", "already_exists", "409"}:
        return True
    if status_int == 400 and "already exists" in msg_val:
        return True
    return False


def upload_file(
    workspace_id: str,
    content_hash: str,
    filename: str,
    data: bytes,
) -> str:
    """
    Validate path components and upload raw bytes to Supabase Storage.

    Uses canonical MIME types (`text/csv` for `.csv`, OOXML MIME for `.xlsx`)
    and `upsert="false"` so pre-existing objects are never silently overwritten.
    Returns the validated storage path only when this call created the new
    object. Raises:
      - `StoragePathValidationError` before touching `service_client()` if any
        path component is invalid.
      - `StorageObjectExistsError` on definitive Storage object collision.
    """
    clean_filename, ext = validate_upload_filename_with_ext(filename)
    storage_path = build_storage_path(workspace_id, content_hash, clean_filename)
    content_type = EXTENSION_MIME_TYPES[ext]
    try:
        service_client().storage.from_(BUCKET).upload(
            path=storage_path,
            file=data,
            file_options={"content-type": content_type, "upsert": "false"},
        )
    except Exception as exc:
        if _is_storage_collision_error(exc):
            logger.warning(
                "Storage object collision ws=%s hash_prefix=%s",
                workspace_id,
                content_hash[:12],
            )
            raise StorageObjectExistsError(
                "A file with this exact content and filename already exists in workspace storage."
            ) from exc
        logger.error(
            "Storage upload failed ws=%s hash_prefix=%s err_type=%s",
            workspace_id,
            content_hash[:12],
            type(exc).__name__,
        )
        raise
    logger.info(
        "Storage upload OK ws=%s hash_prefix=%s mime=%s bytes=%d",
        workspace_id,
        content_hash[:12],
        content_type,
        len(data),
    )
    return storage_path


def delete_storage_object(
    *,
    workspace_id: str,
    content_hash: str,
    filename: str,
    storage_path: str,
) -> None:
    """Delete a validated Storage object after verifying exact workspace/path consistency.

    Intended strictly for compensating cleanup of a newly created object whose
    subsequent metadata insert definitively failed. Never accepts raw unvalidated
    paths.
    """
    validated_path = validate_workspace_storage_path(
        workspace_id,
        storage_path,
        expected_content_hash=content_hash,
        expected_filename=filename,
    )
    service_client().storage.from_(BUCKET).remove([validated_path])
    logger.info(
        "Storage compensating delete OK ws=%s hash_prefix=%s",
        workspace_id,
        content_hash[:12],
    )


def fetch_file(
    *,
    workspace_id: str,
    file_id: str,
    storage_path: str,
    expected_content_hash: str,
    expected_filename: str,
) -> bytes:
    """Download raw bytes from Supabase Storage after independent metadata/path verification.

    Callers MUST retrieve file metadata via an authenticated RLS-scoped client
    first and pass the authorized workspace and file metadata here. No
    unrestricted raw-path download fallback exists.
    """
    authorized = authorize_storage_object(
        workspace_id=workspace_id,
        file_id=file_id,
        storage_path=storage_path,
        expected_content_hash=expected_content_hash,
        expected_filename=expected_filename,
    )
    return service_client().storage.from_(BUCKET).download(authorized.storage_path)
