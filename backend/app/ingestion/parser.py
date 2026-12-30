"""
CSV parsing — reads raw bytes into a pandas DataFrame.

L2.1 implementation; hardened in P0-5 with a shared pre-parse CSV column-count
limit and sanitized error handling.
"""
from __future__ import annotations

import csv
import io

import pandas as pd
from fastapi import HTTPException, status

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class CSVValidationError(ValueError):
    """Raised when CSV input is empty, malformed, or exceeds column limits."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str = "invalid_csv",
        is_limit_exceeded: bool = False,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.is_limit_exceeded = is_limit_exceeded


def decode_csv_bytes(raw: bytes) -> str:
    """Decode CSV bytes with UTF-8 / latin-1 fallback, rejecting ZIP/XLSX magic."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0:
        raise CSVValidationError("CSV file is empty.", reason_code="empty_csv")

    if raw[:4] == b"PK\x03\x04":
        raise CSVValidationError(
            "Binary workbook bytes cannot be parsed as CSV.",
            reason_code="binary_xlsx_as_csv",
        )

    for encoding in ("utf-8", "latin-1"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, ValueError):
            continue

    raise CSVValidationError(
        "Could not decode file — unsupported character encoding.",
        reason_code="unsupported_encoding",
    )


def validate_csv_header_columns(
    text: str,
    *,
    max_columns: int | None = None,
) -> list[str]:
    """Inspect the CSV header row BEFORE expensive `pd.read_csv` materialization.

    Enforces `settings.max_csv_columns` (default 500) so excessively wide CSVs
    are rejected cheaply before pandas allocates column buffers.
    """
    limit = settings.max_csv_columns if max_columns is None else max_columns
    try:
        reader = csv.reader(io.StringIO(text))
        header: list[str] | None = None
        for row in reader:
            if row and any(cell.strip() for cell in row):
                header = row
                break
    except csv.Error as exc:
        raise CSVValidationError(
            "CSV header could not be parsed.",
            reason_code="malformed_csv_header",
        ) from exc

    if not header:
        raise CSVValidationError(
            "CSV is empty or has no columns.",
            reason_code="empty_csv",
        )

    if len(header) > limit:
        raise CSVValidationError(
            f"CSV exceeds maximum allowed column count ({limit:,}).",
            reason_code="csv_column_limit_exceeded",
            is_limit_exceeded=True,
        )

    return [str(col).strip() for col in header]


def parse_csv(
    raw: bytes,
    *,
    max_columns: int | None = None,
) -> pd.DataFrame:
    """
    Parse raw CSV bytes into a DataFrame.

    Tries UTF-8 first, then falls back to latin-1 (covers virtually all
    CSV files seen in practice). Enforces a bounded CSV column-count limit
    before calling `pd.read_csv`. Raises HTTPException 400/413 on failure.

    Returns a DataFrame with string column names (whitespace-stripped).
    """
    limit = settings.max_csv_columns if max_columns is None else max_columns
    try:
        text = decode_csv_bytes(raw)
        validate_csv_header_columns(text, max_columns=limit)
    except CSVValidationError as exc:
        logger.warning("CSV validation rejected file reason=%s", exc.reason_code)
        code = (
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
            if exc.is_limit_exceeded
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=str(exc)) from exc

    try:
        df = pd.read_csv(io.StringIO(text))
    except (pd.errors.ParserError, pd.errors.EmptyDataError, UnicodeError, ValueError) as exc:
        logger.warning("CSV parsing failed err_type=%s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV parsing failed: file is malformed or unreadable.",
        ) from exc

    if df.empty or len(df.columns) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CSV is empty or has no columns.",
        )

    if len(df.columns) > limit:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"CSV exceeds maximum allowed column count ({limit:,}).",
        )

    # Normalise column names — strip whitespace
    df.columns = [str(c).strip() for c in df.columns]

    logger.info("CSV parsed: %d rows x %d columns", len(df), len(df.columns))
    return df
