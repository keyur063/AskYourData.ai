"""
Excel (.xlsx) parsing — reads raw bytes into a list of (sheet_name, DataFrame) pairs.

P2.1.2 implementation.

Handles common "messy" Excel patterns:
  - Multi-row headers / offset headers (blank leading rows): skips blank
    rows above the header by finding the first non-empty row.
  - Merged cells: openpyxl un-merges them before reading; merged header
    cells are forward-filled so column names don't become "Unnamed: N".
  - Hidden sheets: skipped entirely (silently logged, not an error).
  - Completely blank sheets: skipped (logged as warning).
  - Multiple sheets: returns one DataFrame per visible, non-blank sheet.

Column name normalisation (same rules as CSV parser):
  - Whitespace stripped from both ends.
  - Forward-fill empty header cells (from merged-cell un-merging).
  - "Unnamed: N" columns from pandas are replaced with "col_N".
"""
from __future__ import annotations

import re
from typing import Any

import openpyxl
import pandas as pd
from fastapi import HTTPException, status

from app.core.logging import get_logger
from app.ingestion.excel_safety import (
    ExcelLimits,
    ExcelValidationError,
    open_validated_workbook,
    validate_worksheet_bounds,
)

logger = get_logger(__name__)

# Maximum rows to scan when searching for a header row (offset header guard).
_MAX_HEADER_SCAN_ROWS = 20


def _normalise_column_name(name: Any, col_index: int) -> str:
    """Clean a single column header value."""
    s = str(name).strip() if name is not None else ""
    if not s or re.fullmatch(r"Unnamed:\s*\d+", s):
        return f"col_{col_index}"
    return s


def _find_header_row(ws: "openpyxl.worksheet.worksheet.Worksheet") -> int:
    """Return the 0-based row index of the real header row in the sheet.

    Scans up to _MAX_HEADER_SCAN_ROWS rows:
      - Skips completely blank leading rows.
      - Skips single-value title / merged banner rows (rows where every
        non-empty cell has the exact same value, e.g. a merged "Customer
        Master Data" title spanning A2:C2) whenever a later row within the
        scan window has 2 or more distinct non-empty values.
      - Falls back to the first non-blank row for genuine single-column sheets.
      - Returns 0 if the sheet appears blank within the scan window.
    """
    first_non_blank: int | None = None
    for row_idx, row in enumerate(ws.iter_rows(max_row=_MAX_HEADER_SCAN_ROWS)):
        distinct_vals = {
            str(cell.value).strip()
            for cell in row
            if cell.value is not None and str(cell.value).strip()
        }
        if not distinct_vals:
            continue
        if first_non_blank is None:
            first_non_blank = row_idx
        if len(distinct_vals) >= 2:
            return row_idx
    return first_non_blank if first_non_blank is not None else 0


def _sheet_to_dataframe(
    ws: "openpyxl.worksheet.worksheet.Worksheet",
    sheet_name: str,
    *,
    limits: ExcelLimits | None = None,
) -> pd.DataFrame | None:
    """Convert a single openpyxl worksheet to a DataFrame.

    Returns None if the sheet has no usable data.
    Enforces bounded worksheet dimensions, cell counts, and merged-cell
    expansion BEFORE unmerging or row materialization.
    Handles merged cells, merged title banners, offset headers, and unnamed columns.
    """
    lim = limits or ExcelLimits.from_settings()
    validate_worksheet_bounds(ws, limits=lim)

    # Un-merge cells: openpyxl keeps only the top-left value of a merged
    # range; the rest are empty. We copy the top-left value to every cell
    # in each merged range before reading, so forward-fill works correctly
    # and merged title banners collapse to 1 distinct value in _find_header_row.
    # We work on a copy of merge ranges because modifying while iterating fails.
    merged_ranges = list(ws.merged_cells.ranges)
    for merge_range in merged_ranges:
        top_left = ws.cell(merge_range.min_row, merge_range.min_col).value
        ws.unmerge_cells(str(merge_range))
        for row in ws.iter_rows(
            min_row=merge_range.min_row, max_row=merge_range.max_row,
            min_col=merge_range.min_col, max_col=merge_range.max_col,
        ):
            for cell in row:
                cell.value = top_left

    # Find the real header row (skips blank leading rows and single-value title banners).
    header_row_idx = _find_header_row(ws)

    # Bounded row materialization — never rely solely on worksheet dimensions.
    all_rows: list[tuple[Any, ...]] = []
    cells_read = 0
    for row_tuple in ws.iter_rows(values_only=True):
        if len(all_rows) >= lim.max_rows:
            raise ExcelValidationError(
                f"Excel worksheet exceeds maximum allowed rows ({lim.max_rows:,}).",
                reason_code="worksheet_rows_exceeded",
                is_limit_exceeded=True,
            )
        if len(row_tuple) > lim.max_columns:
            raise ExcelValidationError(
                f"Excel worksheet exceeds maximum allowed columns ({lim.max_columns:,}).",
                reason_code="worksheet_columns_exceeded",
                is_limit_exceeded=True,
            )
        cells_read += len(row_tuple)
        if cells_read > lim.max_cells:
            raise ExcelValidationError(
                f"Excel worksheet exceeds maximum allowed cell count ({lim.max_cells:,}).",
                reason_code="worksheet_cells_exceeded",
                is_limit_exceeded=True,
            )
        all_rows.append(row_tuple)

    if not all_rows:
        logger.warning("Sheet '%s' is completely empty — skipping.", sheet_name)
        return None

    # Slice from the detected header row onward.
    data_rows = all_rows[header_row_idx:]
    if not data_rows:
        logger.warning("Sheet '%s' has no data rows after header — skipping.", sheet_name)
        return None

    # Drop completely empty columns across header + body (e.g. phantom trailing
    # columns introduced by a merged title banner wider than the data table).
    num_cols = max(len(r) for r in data_rows)
    keep_col_indices = [
        col_idx
        for col_idx in range(num_cols)
        if any(
            col_idx < len(r) and r[col_idx] is not None and str(r[col_idx]).strip() != ""
            for r in data_rows
        )
    ]
    if not keep_col_indices:
        logger.warning("Sheet '%s' has no non-empty columns — skipping.", sheet_name)
        return None
    data_rows = [
        tuple(r[i] if i < len(r) else None for i in keep_col_indices)
        for r in data_rows
    ]

    header_raw = data_rows[0]
    body_rows = data_rows[1:]

    # Forward-fill empty header cells (handles merged header cells).
    header: list[str] = []
    last = None
    for i, cell_val in enumerate(header_raw):
        s = str(cell_val).strip() if cell_val is not None else ""
        if not s:
            s = str(last).strip() if last is not None else ""
        last = cell_val if cell_val is not None else last
        header.append(_normalise_column_name(s, i))

    if not header:
        logger.warning("Sheet '%s' has no columns — skipping.", sheet_name)
        return None

    # Build DataFrame.
    try:
        df = pd.DataFrame(body_rows, columns=header)
    except ValueError as exc:
        logger.warning("Sheet '%s' DataFrame construction failed: %s — skipping.", sheet_name, exc)
        return None

    # Drop rows where ALL values are None (blank trailing rows).
    df = df.dropna(how="all")

    if df.empty:
        logger.warning("Sheet '%s' has no data rows after blank-row removal — skipping.", sheet_name)
        return None

    logger.info(
        "Sheet '%s' parsed: %d rows x %d columns",
        sheet_name, len(df), len(df.columns),
    )
    return df


def parse_excel(
    raw: bytes,
    *,
    limits: ExcelLimits | None = None,
) -> list[tuple[str, pd.DataFrame]]:
    """Parse raw Excel (.xlsx) bytes into a list of (sheet_name, DataFrame) pairs.

    Only visible, non-blank sheets are returned. Hidden sheets are silently
    skipped (logged at INFO). Blank sheets are also skipped (logged at WARNING).
    Enforces shared bounded Excel validation and always closes archive/workbook
    resources.

    Args:
        raw: Raw bytes of an .xlsx file.
        limits: Optional override for Excel resource limits.

    Returns:
        List of (sheet_name, DataFrame) pairs, one per usable sheet.
        Order matches the sheet tab order in the workbook.

    Raises:
        HTTPException 400: if the bytes are malformed or contain no usable sheets.
        HTTPException 413: if the workbook exceeds safety/resource limits.
    """
    lim = limits or ExcelLimits.from_settings()
    results: list[tuple[str, pd.DataFrame]] = []
    total_sheets = 0

    try:
        with open_validated_workbook(raw, limits=lim) as wb:
            total_sheets = len(wb.sheetnames)
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]

                # Skip hidden sheets.
                if ws.sheet_state != "visible":
                    logger.info("Sheet '%s' is hidden — skipping.", sheet_name)
                    continue

                df = _sheet_to_dataframe(ws, sheet_name, limits=lim)
                if df is not None:
                    results.append((sheet_name, df))
    except ExcelValidationError as exc:
        logger.warning("Excel validation rejected workbook reason=%s", exc.reason_code)
        code = (
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
            if exc.is_limit_exceeded
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(
            status_code=code,
            detail=str(exc),
        ) from exc

    if not results:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Excel workbook contains no usable sheets — all sheets are "
                "hidden, empty, or could not be parsed."
            ),
        )

    logger.info(
        "Excel workbook parsed: %d usable sheet(s) from %d total.",
        len(results), total_sheets,
    )
    return results
