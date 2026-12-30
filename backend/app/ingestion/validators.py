"""
File validation — type checks and size cap.

P2.1.2: extended to accept .xlsx (Excel) alongside .csv.
Original L2.1 implementation covered .csv only.

Max file size: MAX_FILE_SIZE_MB from settings (default 5 MB).
Allowed extensions: .csv, .xlsx
"""
from fastapi import HTTPException, UploadFile, status

from app.core.config import settings
from app.core.logging import get_logger
from app.ingestion.storage import (
    ALLOWED_STORAGE_EXTENSIONS,
    StoragePathValidationError,
    validate_upload_filename_with_ext,
)

logger = get_logger(__name__)

_UPLOAD_READ_CHUNK_BYTES = 64 * 1024  # 64 KiB bounded chunk reads

ALLOWED_EXTENSIONS = set(ALLOWED_STORAGE_EXTENSIONS)

# MIME types seen in practice for CSV and Excel.
# Extension is the canonical check — MIME is best-effort (browsers vary).
ALLOWED_MIME_TYPES = {
    # CSV
    "text/csv", "text/plain", "application/csv",
    "application/vnd.ms-excel", "application/octet-stream",
    # Excel (.xlsx = OOXML)
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/zip",  # Some browsers send zip for xlsx
}


async def validate_upload(file: UploadFile) -> tuple[bytes, str]:
    """Validate an uploaded file and return its raw bytes and detected extension.

    Checks (fail-closed, before parsing or Storage/DB writes):
      1. Filename satisfies strict Storage-safe validation and has an allowed
         extension (.csv or .xlsx).
      2. Content-Type is in the allow list (best-effort; browsers vary).
      3. File size is read in bounded 64 KiB chunks and must be non-empty
         and <= MAX_FILE_SIZE_MB (default 5 MiB).

    Returns:
        Tuple of (raw_bytes, extension) where extension is ".csv" or ".xlsx".

    Raises:
        HTTPException 400/413 on validation failure.
    """
    try:
        filename, ext = validate_upload_filename_with_ext(file.filename)
    except StoragePathValidationError as exc:
        logger.warning("Upload filename rejected reason=%s", exc.reason_code)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    # MIME type (best effort — logged only after filename is validated safe)
    content_type = (file.content_type or "").lower()
    if content_type and content_type not in ALLOWED_MIME_TYPES:
        logger.warning(
            "Unexpected MIME type '%s' for validated upload ext='%s' — allowing.",
            content_type, ext,
        )

    # Size check — fast-fail if spooled size is already known to exceed cap,
    # then read in bounded chunks so we never buffer unbounded uploads.
    max_bytes = settings.max_file_size_mb * 1024 * 1024
    declared_size = getattr(file, "size", None)
    if isinstance(declared_size, int) and declared_size > max_bytes:
        logger.warning(
            "Upload rejected via file.size limit=%d ext='%s'",
            max_bytes, ext,
        )
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(
                f"File too large: exceeds maximum allowed size of "
                f"{settings.max_file_size_mb} MB."
            ),
        )

    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        chunk = await file.read(_UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            logger.warning(
                "Upload rejected during bounded chunk read limit=%d ext='%s'",
                max_bytes, ext,
            )
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=(
                    f"File too large: exceeds maximum allowed size of "
                    f"{settings.max_file_size_mb} MB."
                ),
            )
        chunks.append(chunk)

    if total_bytes == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File is empty.",
        )

    raw = b"".join(chunks)
    logger.info("Upload validated: '%s', %d bytes, ext='%s'", filename, total_bytes, ext)
    return raw, ext


# ---------------------------------------------------------------------------
# Backwards-compat alias — existing tests call validate_csv_upload.
# Deprecated; new code should call validate_upload.
# ---------------------------------------------------------------------------

async def validate_csv_upload(file: UploadFile) -> bytes:
    """Validate a CSV upload. Deprecated alias for validate_upload()."""
    raw, _ = await validate_upload(file)
    return raw
