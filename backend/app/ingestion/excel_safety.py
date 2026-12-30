"""
Shared bounded Excel (.xlsx / OOXML) safety validation (P0-4 / SH-7).

Used consistently across:
  - Ingestion (`app.ingestion.excel_parser`)
  - Query execution (`app.execution.duckdb_backend`)
  - Relationship detection (`app.catalog.relationship_detection`)

Security guarantees:
  - Never relies solely on ZIP central-directory header declarations or
    worksheet `<dimension>` tags: streams and counts actual decompressed bytes
    across every archive entry and streaming-parses worksheet XML for actual
    row/column/cell counts and merged-cell expansion BEFORE `openpyxl`
    materializes cell objects.
  - Rejects encrypted archives, malformed ZIP/XML, XML DTD/ENTITY declarations,
    excessive ZIP entry counts, decompression bombs, oversized dimensions,
    excessive cell counts, and merged-cell expansion bombs.
  - Always closes ZIP archives, entry streams, and `openpyxl` workbooks.
  - Produces sanitized error messages with no internal paths or raw XML payloads.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import io
import re
from typing import Any
import xml.etree.ElementTree as ET
import zipfile
import zlib

import openpyxl

from app.core.config import settings

_STREAM_CHUNK_BYTES = 64 * 1024
_CELL_REF_RE = re.compile(r"^\$?([A-Za-z]{1,4})\$?(\d{1,7})$")


class ExcelValidationError(ValueError):
    """Raised when an Excel workbook is malformed or exceeds safety limits."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str = "invalid_excel_workbook",
        is_limit_exceeded: bool = False,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.is_limit_exceeded = is_limit_exceeded


@dataclass(frozen=True)
class ExcelLimits:
    """Bounded resource limits for Excel workbook inspection and materialization."""

    max_zip_entries: int
    max_uncompressed_bytes: int
    max_sheets: int
    max_rows: int
    max_columns: int
    max_cells: int
    max_merged_ranges: int
    max_merged_cells: int

    @classmethod
    def from_settings(cls) -> "ExcelLimits":
        return cls(
            max_zip_entries=settings.max_excel_zip_entries,
            max_uncompressed_bytes=settings.max_excel_uncompressed_bytes,
            max_sheets=settings.max_excel_sheets,
            max_rows=settings.max_excel_rows,
            max_columns=settings.max_excel_columns,
            max_cells=settings.max_excel_cells,
            max_merged_ranges=settings.max_excel_merged_ranges,
            max_merged_cells=settings.max_excel_merged_cells,
        )


def _col_letters_to_index(letters: str) -> int:
    col = 0
    for ch in letters.upper():
        col = col * 26 + (ord(ch) - ord("A") + 1)
    return col


def _parse_cell_ref(ref: str) -> tuple[int, int] | None:
    """Parse an A1-style reference into 1-based `(row, col)` or None."""
    m = _CELL_REF_RE.fullmatch(ref.strip())
    if not m:
        return None
    col = _col_letters_to_index(m.group(1))
    row = int(m.group(2))
    if row <= 0 or col <= 0:
        return None
    return row, col


def _parse_range_ref(ref: str) -> tuple[int, int, int, int] | None:
    """Parse `'A1:C10'` or `'A1'` into `(min_row, min_col, max_row, max_col)`."""
    text = ref.strip()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        if len(parts) != 2:
            return None
        start = _parse_cell_ref(parts[0])
        end = _parse_cell_ref(parts[1])
        if start is None or end is None:
            return None
        r1, c1 = start
        r2, c2 = end
        if r2 < r1 or c2 < c1:
            return None
        return r1, c1, r2, c2
    single = _parse_cell_ref(text)
    if single is None:
        return None
    return single[0], single[1], single[0], single[1]


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _is_worksheet_xml_path(normalized_lower_name: str) -> bool:
    return (
        normalized_lower_name.startswith("xl/worksheets/")
        and normalized_lower_name.endswith(".xml")
        and "/_rels/" not in normalized_lower_name
    )


def _check_grid_bounds(
    rows: int,
    cols: int,
    limits: ExcelLimits,
    *,
    reason_prefix: str = "worksheet",
) -> None:
    if rows > limits.max_rows:
        raise ExcelValidationError(
            f"Excel worksheet exceeds maximum allowed rows ({limits.max_rows:,}).",
            reason_code=f"{reason_prefix}_rows_exceeded",
            is_limit_exceeded=True,
        )
    if cols > limits.max_columns:
        raise ExcelValidationError(
            f"Excel worksheet exceeds maximum allowed columns ({limits.max_columns:,}).",
            reason_code=f"{reason_prefix}_columns_exceeded",
            is_limit_exceeded=True,
        )
    if rows > 0 and cols > 0 and (rows * cols) > limits.max_cells:
        raise ExcelValidationError(
            f"Excel worksheet exceeds maximum allowed cell count ({limits.max_cells:,}).",
            reason_code=f"{reason_prefix}_cells_exceeded",
            is_limit_exceeded=True,
        )


def _scan_worksheet_xml(xml_bytes: bytes, limits: ExcelLimits) -> None:
    """Streaming-validate declared dimensions, actual cell coordinates/counts,
    and merged-cell expansion BEFORE openpyxl builds its in-memory object model.
    """
    actual_row_count = 0
    current_row = 0
    current_col = 0
    actual_max_row = 0
    actual_max_col = 0
    actual_cell_count = 0
    merged_range_count = 0
    merged_cells_total = 0

    try:
        context = ET.iterparse(io.BytesIO(xml_bytes), events=("start", "end"))
        for event, elem in context:
            tag = _local_tag(elem.tag)

            if event == "start":
                if tag == "row":
                    actual_row_count += 1
                    r_attr = elem.attrib.get("r")
                    if r_attr is not None:
                        try:
                            row_num = int(r_attr)
                        except ValueError as exc:
                            raise ExcelValidationError(
                                "Excel worksheet contains a malformed row index.",
                                reason_code="malformed_xml",
                            ) from exc
                        if row_num <= 0:
                            raise ExcelValidationError(
                                "Excel worksheet contains an invalid row index.",
                                reason_code="malformed_xml",
                            )
                        current_row = row_num
                    else:
                        current_row += 1
                    current_col = 0
                    if current_row > actual_max_row:
                        actual_max_row = current_row
                    if actual_row_count > limits.max_rows or actual_max_row > limits.max_rows:
                        raise ExcelValidationError(
                            f"Excel worksheet exceeds maximum allowed rows ({limits.max_rows:,}).",
                            reason_code="worksheet_rows_exceeded",
                            is_limit_exceeded=True,
                        )
                    if actual_max_col > 0 and (actual_max_row * actual_max_col) > limits.max_cells:
                        raise ExcelValidationError(
                            f"Excel worksheet exceeds maximum allowed cell count ({limits.max_cells:,}).",
                            reason_code="worksheet_cells_exceeded",
                            is_limit_exceeded=True,
                        )
                continue

            # event == "end"
            if tag == "dimension":
                ref = elem.attrib.get("ref")
                if ref:
                    parsed = _parse_range_ref(ref)
                    if parsed is None:
                        raise ExcelValidationError(
                            "Excel worksheet contains a malformed dimension range.",
                            reason_code="malformed_xml",
                        )
                    _, _, dim_max_row, dim_max_col = parsed
                    _check_grid_bounds(dim_max_row, dim_max_col, limits, reason_prefix="worksheet_dimension")
                elem.clear()

            elif tag == "c":
                actual_cell_count += 1
                if actual_cell_count > limits.max_cells:
                    raise ExcelValidationError(
                        f"Excel worksheet exceeds maximum allowed cell count ({limits.max_cells:,}).",
                        reason_code="worksheet_cells_exceeded",
                        is_limit_exceeded=True,
                    )
                r_attr = elem.attrib.get("r")
                if r_attr:
                    coords = _parse_cell_ref(r_attr)
                    if coords is None:
                        raise ExcelValidationError(
                            "Excel worksheet contains a malformed cell reference.",
                            reason_code="malformed_xml",
                        )
                    cell_row, cell_col = coords
                    current_col = cell_col
                    if cell_row > actual_max_row:
                        actual_max_row = cell_row
                    if cell_col > actual_max_col:
                        actual_max_col = cell_col
                else:
                    current_col += 1
                    if current_row == 0:
                        current_row = 1
                    if current_row > actual_max_row:
                        actual_max_row = current_row
                    if current_col > actual_max_col:
                        actual_max_col = current_col

                _check_grid_bounds(actual_max_row, actual_max_col, limits)
                elem.clear()

            elif tag == "mergeCell":
                merged_range_count += 1
                if merged_range_count > limits.max_merged_ranges:
                    raise ExcelValidationError(
                        f"Excel worksheet exceeds maximum allowed merged ranges ({limits.max_merged_ranges:,}).",
                        reason_code="merged_ranges_exceeded",
                        is_limit_exceeded=True,
                    )
                ref = elem.attrib.get("ref")
                if not ref:
                    raise ExcelValidationError(
                        "Excel worksheet contains a malformed merged cell range.",
                        reason_code="malformed_xml",
                    )
                parsed = _parse_range_ref(ref)
                if parsed is None:
                    raise ExcelValidationError(
                        "Excel worksheet contains a malformed merged cell range.",
                        reason_code="malformed_xml",
                    )
                r1, c1, r2, c2 = parsed
                _check_grid_bounds(r2, c2, limits, reason_prefix="merged_cell_bounds")
                span = (r2 - r1 + 1) * (c2 - c1 + 1)
                merged_cells_total += span
                if merged_cells_total > limits.max_merged_cells:
                    raise ExcelValidationError(
                        f"Excel worksheet merged-cell expansion exceeds maximum allowed cells ({limits.max_merged_cells:,}).",
                        reason_code="merged_cells_exceeded",
                        is_limit_exceeded=True,
                    )
                elem.clear()

            elif tag == "row":
                elem.clear()

    except ExcelValidationError:
        raise
    except ET.ParseError as exc:
        raise ExcelValidationError(
            "Malformed Excel worksheet XML.",
            reason_code="malformed_xml",
        ) from exc


def validate_excel_bytes(
    raw: bytes,
    *,
    limits: ExcelLimits | None = None,
) -> None:
    """Validate raw `.xlsx` bytes before opening with `openpyxl`.

    Enforces:
      1. Valid non-empty OOXML ZIP archive (rejects encrypted or corrupt ZIPs).
      2. Entry count <= `limits.max_zip_entries`.
      3. Declared AND actual stream-decompressed total bytes <= `limits.max_uncompressed_bytes`.
      4. No XML `<!DOCTYPE` or `<!ENTITY` declarations in XML/rels entries.
      5. Worksheet count <= `limits.max_sheets`.
      6. Per-worksheet declared dimensions, actual row/column/cell counts, and
         merged-cell expansion bounds before `openpyxl` materializes cell objects.
    """
    lim = limits or ExcelLimits.from_settings()
    if not isinstance(raw, (bytes, bytearray)) or len(raw) == 0:
        raise ExcelValidationError(
            "Excel file is empty.",
            reason_code="empty_excel_file",
        )

    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            infos = zf.infolist()
            if not infos:
                raise ExcelValidationError(
                    "Excel archive is empty.",
                    reason_code="invalid_zip_archive",
                )
            if len(infos) > lim.max_zip_entries:
                raise ExcelValidationError(
                    f"Excel archive exceeds maximum entry count ({lim.max_zip_entries:,}).",
                    reason_code="zip_entry_count_exceeded",
                    is_limit_exceeded=True,
                )

            declared_total = 0
            has_content_types = False
            for info in infos:
                if info.flag_bits & 0x1:
                    raise ExcelValidationError(
                        "Encrypted Excel archives are not supported.",
                        reason_code="encrypted_zip_archive",
                    )
                if info.file_size < 0 or info.compress_size < 0:
                    raise ExcelValidationError(
                        "Excel archive contains invalid entry metadata.",
                        reason_code="invalid_zip_entry_size",
                    )
                declared_total += info.file_size
                if declared_total > lim.max_uncompressed_bytes:
                    raise ExcelValidationError(
                        "Excel archive exceeds maximum decompressed size limit.",
                        reason_code="zip_uncompressed_size_exceeded",
                        is_limit_exceeded=True,
                    )
                norm_name = info.filename.replace("\\", "/").lstrip("/").lower()
                if norm_name == "[content_types].xml":
                    has_content_types = True

            if not has_content_types:
                raise ExcelValidationError(
                    "File is not a valid Excel (.xlsx) workbook.",
                    reason_code="invalid_ooxml_archive",
                )

            # Stream-decompress every entry to verify ACTUAL decompressed size
            # (never trust ZIP central-directory header sizes alone).
            actual_total_bytes = 0
            worksheet_xml_count = 0
            for info in infos:
                if info.is_dir():
                    continue
                norm_name = info.filename.replace("\\", "/").lstrip("/").lower()
                is_xml_like = norm_name.endswith((".xml", ".rels"))
                is_worksheet = _is_worksheet_xml_path(norm_name)

                if is_worksheet:
                    worksheet_xml_count += 1
                    if worksheet_xml_count > lim.max_sheets:
                        raise ExcelValidationError(
                            f"Excel workbook exceeds maximum allowed worksheets ({lim.max_sheets:,}).",
                            reason_code="worksheet_count_exceeded",
                            is_limit_exceeded=True,
                        )

                ws_chunks: list[bytes] = []
                overlap_tail = b""
                with zf.open(info, "r") as stream:
                    while True:
                        remaining = lim.max_uncompressed_bytes - actual_total_bytes
                        to_read = min(_STREAM_CHUNK_BYTES, remaining + 1)
                        chunk = stream.read(to_read)
                        if not chunk:
                            break
                        actual_total_bytes += len(chunk)
                        if actual_total_bytes > lim.max_uncompressed_bytes:
                            raise ExcelValidationError(
                                "Excel archive exceeds maximum decompressed size limit.",
                                reason_code="zip_uncompressed_size_exceeded",
                                is_limit_exceeded=True,
                            )
                        if is_xml_like:
                            window = (overlap_tail + chunk).upper()
                            if b"<!ENTITY" in window or b"<!DOCTYPE" in window:
                                raise ExcelValidationError(
                                    "Excel workbook contains disallowed XML declarations.",
                                    reason_code="disallowed_xml_entity",
                                )
                            overlap_tail = chunk[-16:]
                        if is_worksheet:
                            ws_chunks.append(chunk)

                if is_worksheet and ws_chunks:
                    _scan_worksheet_xml(b"".join(ws_chunks), lim)

    except ExcelValidationError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, RuntimeError, ValueError) as exc:
        raise ExcelValidationError(
            "Invalid or corrupted Excel (.xlsx) file.",
            reason_code="invalid_zip_archive",
        ) from exc


def validate_worksheet_bounds(
    ws: Any,
    *,
    limits: ExcelLimits | None = None,
) -> None:
    """Validate an opened openpyxl worksheet BEFORE unmerging or materializing rows."""
    lim = limits or ExcelLimits.from_settings()
    max_row = int(ws.max_row or 0)
    max_col = int(ws.max_column or 0)
    _check_grid_bounds(max_row, max_col, lim)

    merged_ranges = list(ws.merged_cells.ranges)
    if len(merged_ranges) > lim.max_merged_ranges:
        raise ExcelValidationError(
            f"Excel worksheet exceeds maximum allowed merged ranges ({lim.max_merged_ranges:,}).",
            reason_code="merged_ranges_exceeded",
            is_limit_exceeded=True,
        )

    merged_cells_total = 0
    for mr in merged_ranges:
        _check_grid_bounds(int(mr.max_row), int(mr.max_col), lim, reason_prefix="merged_cell_bounds")
        span = (int(mr.max_row) - int(mr.min_row) + 1) * (int(mr.max_col) - int(mr.min_col) + 1)
        merged_cells_total += span
        if merged_cells_total > lim.max_merged_cells:
            raise ExcelValidationError(
                f"Excel worksheet merged-cell expansion exceeds maximum allowed cells ({lim.max_merged_cells:,}).",
                reason_code="merged_cells_exceeded",
                is_limit_exceeded=True,
            )


@contextmanager
def open_validated_workbook(
    raw: bytes,
    *,
    limits: ExcelLimits | None = None,
    loader: Callable[..., Any] | None = None,
) -> Iterator[Any]:
    """Validate raw `.xlsx` bytes, open with `openpyxl`, and guarantee `wb.close()`."""
    lim = limits or ExcelLimits.from_settings()
    validate_excel_bytes(raw, limits=lim)

    load_fn = loader or openpyxl.load_workbook
    try:
        wb = load_fn(io.BytesIO(raw), data_only=True)
    except ExcelValidationError:
        raise
    except Exception as exc:
        raise ExcelValidationError(
            "Could not open Excel workbook.",
            reason_code="workbook_open_failed",
        ) from exc

    try:
        if len(wb.sheetnames) > lim.max_sheets:
            raise ExcelValidationError(
                f"Excel workbook exceeds maximum allowed worksheets ({lim.max_sheets:,}).",
                reason_code="worksheet_count_exceeded",
                is_limit_exceeded=True,
            )
        yield wb
    finally:
        close_fn = getattr(wb, "close", None)
        if callable(close_fn):
            close_fn()
