"""
Session 2 Pre-Deployment Hardening regression tests.

Covers all five P0 hardening groups + error/logging sanitization:
  - P0-4 / SH-7: Shared bounded Excel safety across ingestion, query execution,
                 and relationship detection (ZIP entry count, actual decompressed
                 bytes vs forged ZIP headers, declared vs actual worksheet
                 dimensions & cell counts, merged-cell expansion bombs, XML
                 DTD/ENTITY rejection, workbook closure, multi-sheet preservation).
  - P0-5: Upload resource limits (bounded chunked reads, 5 MiB limit, pre-multipart
          ASGI body limit with Content-Length and chunked/missing Content-Length,
          multipart overhead allowance, consistent CSV column-count limit across
          ingestion, execution, and relationship detection).
  - P0-6: DuckDB resource controls (memory 256 MB, threads 1, external access and
          extension auto-install/load disabled, locked config, bounded fetchmany
          with explicit truncation, 3-join cap across IR/safety/compiler/executor,
          timeout cancellation + synchronized connection cleanup).
  - P0-7: Non-blocking concurrency & Groq controls (bounded 2 concurrent heavy ops,
          saturation 503 + Retry-After, release on error, NO premature release on
          cancellation while background worker continues, /health responsiveness
          under heavy saturation, Groq 30s timeout / bounded retries / 2048 token
          cap / sanitized errors / BYOK & structured IR preservation).
  - P0-8: Lightweight bounded thread-safe in-memory rate limiting (15/min query,
          10/min upload, 20/min workspace/key mutations, 30/min per-IP invalid/pre-auth
          traffic, HTTP 429 + Retry-After, user isolation, spoofed forwarded-header
          rejection, trusted-proxy right-to-left parsing, deterministic expiry,
          bounded bucket memory, /health exemption).
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import struct
import threading
import time
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4
import zipfile

from cryptography.fernet import Fernet
import duckdb
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.testclient import TestClient
import httpx
import openpyxl
from pydantic import ValidationError
import pytest

os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
from app.core.config import Settings, settings
import app.core.config as config_mod
if not config_mod.settings.encryption_key:
    os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    config_mod.settings = Settings()

from app.api.files import router as files_router
from app.api.me import router as me_router
from app.api.query import router as query_router
from app.api.workspaces import router as workspaces_router
from app.catalog.relationship_detection import (
    ColumnMetadata,
    TableMetadata,
    _load_candidate_table_dataframes,
    _parse_bounded_csv_columns,
    _preflight_excel_zip,
    detect_relationships,
)
from app.core.body_limit import RequestBodyLimitMiddleware
from app.core.concurrency import ConcurrencyLimitExceededError, HeavyOperationLimiter
from app.core.rate_limit import (
    BoundedInMemoryRateLimiter,
    extract_client_ip,
    rate_limiter,
)
from app.core.security import CurrentUser, require_user
from app.execution.duckdb_backend import (
    ComplexityCapError,
    FileLoadError,
    JoinCompilationError,
    QueryTimeoutError,
    TableSource,
    _create_hardened_connection,
    compile_ir,
    execute_multi_table_query,
    execute_query,
)
from app.execution.safety_validator import JoinSafetyError, validate_join_safety
from app.ingestion.excel_parser import parse_excel
from app.ingestion.excel_safety import (
    ExcelLimits,
    ExcelValidationError,
    open_validated_workbook,
    validate_excel_bytes,
)
from app.ingestion.parser import CSVValidationError, parse_csv, validate_csv_header_columns
from app.ingestion.validators import validate_upload
from app.ir.validator import IRValidationError, validate_ir
from app.llm.adapters.groq_adapter import GroqAdapter
from app.llm.planner import plan_query
from app.llm.provider_interface import LLMProviderError, LLMValidationError
from app.main import app as main_app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_valid_xlsx(sheets: list[tuple[str, list[list[Any]]]]) -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets:
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _replace_zip_entry(raw_zip: bytes, target_name: str, new_data: bytes) -> bytes:
    """Rebuild an xlsx ZIP replacing one entry's bytes cleanly."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zin, zipfile.ZipFile(
        out, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        for item in zin.infolist():
            data = new_data if item.filename == target_name else zin.read(item.filename)
            zout.writestr(item.filename, data)
    return out.getvalue()


def _forge_zip_header_file_size(raw_zip: bytes, entry_name: str, fake_size: int) -> bytes:
    """Tamper with BOTH local and central-directory uncompressed-size fields in a ZIP
    so `ZipInfo.file_size` lies (reports `fake_size`) while the actual deflate stream
    decompresses to the true much larger size.
    """
    data = bytearray(raw_zip)
    name_bytes = entry_name.encode("utf-8")

    # Patch Central Directory file header (signature PK\x01\x02)
    cd_pos = data.find(b"PK\x01\x02")
    while cd_pos != -1:
        name_len = struct.unpack_from("<H", data, cd_pos + 28)[0]
        extra_len = struct.unpack_from("<H", data, cd_pos + 30)[0]
        comment_len = struct.unpack_from("<H", data, cd_pos + 32)[0]
        local_offset = struct.unpack_from("<I", data, cd_pos + 42)[0]
        entry_fn = bytes(data[cd_pos + 46 : cd_pos + 46 + name_len])
        if entry_fn == name_bytes:
            # Central directory uncompressed size is at offset +24
            struct.pack_into("<I", data, cd_pos + 24, fake_size)
            # Local file header uncompressed size is at local_offset +22
            if bytes(data[local_offset : local_offset + 4]) == b"PK\x03\x04":
                struct.pack_into("<I", data, local_offset + 22, fake_size)
        cd_pos = data.find(b"PK\x01\x02", cd_pos + 46 + name_len + extra_len + comment_len)

    return bytes(data)


def _make_ooxml_with_custom_sheet_xml(sheet_xml: bytes) -> bytes:
    base = _make_valid_xlsx([("Sheet1", [["a"], [1]])])
    return _replace_zip_entry(base, "xl/worksheets/sheet1.xml", sheet_xml)


def _make_tight_limits(**overrides: Any) -> ExcelLimits:
    defaults = dict(
        max_zip_entries=500,
        max_uncompressed_bytes=50 * 1024 * 1024,
        max_sheets=25,
        max_rows=200_000,
        max_columns=500,
        max_cells=2_000_000,
        max_merged_ranges=10_000,
        max_merged_cells=50_000,
    )
    defaults.update(overrides)
    return ExcelLimits(**defaults)


@pytest.fixture(autouse=True)
def _reset_rate_limiter_per_test():
    """Ensure every test starts and ends with clean in-memory rate-limit state."""
    rate_limiter.reset()
    yield
    rate_limiter.reset()


# =========================================================================
# 0. Settings validation
# =========================================================================

class TestSettingsValidation:
    """Hardened defaults exist and invalid bounds fail validation."""

    def test_conservative_defaults(self):
        s = Settings(_env_file=None)
        assert s.max_file_size_mb == 5
        assert s.max_csv_columns == 500
        assert s.duckdb_memory_limit_mb == 256
        assert s.duckdb_threads == 1
        assert s.query_timeout_seconds == 10
        assert s.max_returned_rows == 1_000
        assert s.max_query_joins == 3
        assert s.max_concurrent_heavy_ops == 2
        assert s.groq_timeout_seconds == 30.0
        assert s.groq_max_retries == 2
        assert s.groq_max_output_tokens == 2048
        assert s.rate_limit_queries_per_minute == 15
        assert s.rate_limit_uploads_per_minute == 10
        assert s.rate_limit_mutations_per_minute == 20
        assert s.rate_limit_auth_failures_per_minute == 30
        assert s.trusted_proxy_cidrs == ""

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"duckdb_memory_limit_mb": 4},
            {"duckdb_threads": 0},
            {"query_timeout_seconds": 0},
            {"max_returned_rows": 0},
            {"max_query_joins": -1},
            {"max_concurrent_heavy_ops": 0},
            {"max_csv_columns": 0},
            {"groq_timeout_seconds": 0.1},
            {"groq_max_output_tokens": 10},
        ],
    )
    def test_invalid_limits_rejected(self, kwargs: dict[str, Any]):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **kwargs)


# =========================================================================
# 1. P0-4 / SH-7 — Shared Bounded Excel Safety
# =========================================================================

class TestExcelSafety:
    """Shared bounded Excel validation across ingestion, execution, and detection."""

    def test_forged_zip_header_and_decompression_bomb_caught_before_openpyxl(self):
        """Both (a) a real high-ratio deflate bomb and (b) a forged ZIP header
        claiming `file_size=10` for a 200 KB payload are rejected during actual
        streaming decompression BEFORE `openpyxl.load_workbook` is ever called.
        """
        big_padding = b"A" * 200_000  # compresses down to ~212 bytes (~940:1 ratio)
        base = _make_valid_xlsx([("Data", [["col"], [1]])])
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(base), "r") as zin, zipfile.ZipFile(
            buf, "w", compression=zipfile.ZIP_DEFLATED
        ) as zout:
            for item in zin.infolist():
                zout.writestr(item.filename, zin.read(item.filename))
            zout.writestr("xl/bomb_payload.txt", big_padding)
        real_bomb = buf.getvalue()
        assert len(real_bomb) < 10_000  # tiny compressed archive

        limits = _make_tight_limits(max_uncompressed_bytes=50_000)

        # (a) Real high-ratio decompression bomb rejected as size exceeded before openpyxl
        with patch("openpyxl.load_workbook") as spy_load:
            with pytest.raises(ExcelValidationError) as exc_info:
                with open_validated_workbook(real_bomb, limits=limits):
                    pass
            assert exc_info.value.reason_code == "zip_uncompressed_size_exceeded"
            assert exc_info.value.is_limit_exceeded is True
            spy_load.assert_not_called()

        # (b) Forged ZIP header claiming file_size=10 (which would fool a header-only
        #     validator!) is still caught by actual stream decompression before openpyxl.
        forged = _forge_zip_header_file_size(real_bomb, "xl/bomb_payload.txt", 10)
        with zipfile.ZipFile(io.BytesIO(forged), "r") as zf:
            assert zf.getinfo("xl/bomb_payload.txt").file_size == 10

        with patch("openpyxl.load_workbook") as spy_load:
            with pytest.raises(ExcelValidationError) as exc_info:
                with open_validated_workbook(forged, limits=limits):
                    pass
            assert exc_info.value.reason_code in (
                "zip_uncompressed_size_exceeded",
                "invalid_zip_archive",
            )
            spy_load.assert_not_called()

    def test_zip_entry_count_exceeded_rejected(self):
        base = _make_valid_xlsx([("Data", [["a"], [1]])])
        limits = _make_tight_limits(max_zip_entries=2)
        with pytest.raises(ExcelValidationError) as exc_info:
            validate_excel_bytes(base, limits=limits)
        assert exc_info.value.reason_code == "zip_entry_count_exceeded"
        assert exc_info.value.is_limit_exceeded is True

    def test_non_ooxml_zip_and_corrupt_bytes_rejected_gracefully(self):
        # Plain ZIP without [Content_Types].xml
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("hello.txt", "world")
        with pytest.raises(ExcelValidationError) as exc_info:
            validate_excel_bytes(buf.getvalue())
        assert exc_info.value.reason_code == "invalid_ooxml_archive"

        # Ingestion returns clean 400
        with pytest.raises(HTTPException) as http_exc:
            parse_excel(buf.getvalue())
        assert http_exc.value.status_code == 400

        # Execution returns clean FileLoadError
        with pytest.raises(FileLoadError, match="Could not open Excel workbook"):
            execute_query('SELECT * FROM "data"', buf.getvalue(), source_sheet="Sheet1")

    def test_xml_entity_doctype_bomb_rejected_before_openpyxl(self):
        xxe_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<!DOCTYPE worksheet [<!ENTITY lol "lololol">]>'
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>&lol;</t></is></c></row></sheetData>'
            b'</worksheet>'
        )
        raw = _make_ooxml_with_custom_sheet_xml(xxe_xml)
        with patch("openpyxl.load_workbook") as spy_load:
            with pytest.raises(HTTPException) as http_exc:
                parse_excel(raw)
            assert http_exc.value.status_code == 400
            spy_load.assert_not_called()

        with patch("openpyxl.load_workbook") as spy_load:
            with pytest.raises(ExcelValidationError) as exc_info:
                validate_excel_bytes(raw)
            assert exc_info.value.reason_code == "disallowed_xml_entity"
            spy_load.assert_not_called()

    def test_declared_dimension_bomb_rejected_before_openpyxl(self):
        huge_dim_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<dimension ref="A1:XFD1048576"/>'
            b'<sheetData><row r="1"><c r="A1"><v>1</v></c></row></sheetData>'
            b'</worksheet>'
        )
        raw = _make_ooxml_with_custom_sheet_xml(huge_dim_xml)
        with patch("openpyxl.load_workbook") as spy_load:
            with pytest.raises(HTTPException) as exc_info:
                parse_excel(raw)
            assert exc_info.value.status_code == 413
            spy_load.assert_not_called()

    def test_forged_small_dimension_with_actual_far_cell_caught_before_openpyxl(self):
        """A worksheet claiming `<dimension ref='A1:B2'/>` while placing a cell at
        row 500,000 must still be caught before openpyxl materialization.
        """
        forged_dim_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<dimension ref="A1:B2"/>'
            b'<sheetData>'
            b'<row r="1"><c r="A1"><v>1</v></c></row>'
            b'<row r="500000"><c r="A500000"><v>2</v></c></row>'
            b'</sheetData>'
            b'</worksheet>'
        )
        raw = _make_ooxml_with_custom_sheet_xml(forged_dim_xml)
        with patch("openpyxl.load_workbook") as spy_load:
            with pytest.raises(ExcelValidationError) as exc_info:
                validate_excel_bytes(raw)
            assert exc_info.value.reason_code == "worksheet_rows_exceeded"
            spy_load.assert_not_called()

    def test_merged_cell_expansion_bomb_rejected_before_unmerge_across_all_paths(self):
        """A single `<mergeCell ref='A1:Z5000'/>` (130,000 expanded cells) exceeds
        the 50,000 merged-cell expansion cap and is rejected in ingestion, query
        execution, AND relationship detection before openpyxl materializes it.
        """
        merge_bomb_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<dimension ref="A1:Z5000"/>'
            b'<sheetData><row r="1"><c r="A1"><v>1</v></c></row></sheetData>'
            b'<mergeCells count="1"><mergeCell ref="A1:Z5000"/></mergeCells>'
            b'</worksheet>'
        )
        raw = _make_ooxml_with_custom_sheet_xml(merge_bomb_xml)

        # 1. Ingestion rejects with 413 before openpyxl
        with patch("openpyxl.load_workbook") as spy_load:
            with pytest.raises(HTTPException) as exc_info:
                parse_excel(raw)
            assert exc_info.value.status_code == 413
            spy_load.assert_not_called()

        # 2. Query execution rejects with FileLoadError before openpyxl
        with patch("openpyxl.load_workbook") as spy_load:
            with pytest.raises(FileLoadError, match="Could not open Excel workbook"):
                execute_query('SELECT * FROM "data"', raw, source_sheet="Sheet1")
            spy_load.assert_not_called()

        # 3. Relationship detection preflight rejects with exact reason_code
        ok, reason = _preflight_excel_zip(raw)
        assert ok is False
        assert reason == "merged_cells_exceeded"

    def test_workbook_close_guaranteed_on_success_and_error(self):
        raw = _make_valid_xlsx([("Orders", [["id", "val"], [1, 10], [2, 20]])])
        real_wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
        close_called = []
        orig_close = real_wb.close
        real_wb.close = lambda: (close_called.append(True), orig_close())[1]

        with open_validated_workbook(raw, loader=lambda *a, **kw: real_wb) as wb:
            assert wb.sheetnames == ["Orders"]
        assert len(close_called) == 1

        # Also closes if consumer raises inside context manager
        real_wb2 = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
        close_called2 = []
        orig_close2 = real_wb2.close
        real_wb2.close = lambda: (close_called2.append(True), orig_close2())[1]

        with pytest.raises(RuntimeError, match="boom"):
            with open_validated_workbook(raw, loader=lambda *a, **kw: real_wb2):
                raise RuntimeError("boom")
        assert len(close_called2) == 1

    def test_valid_multisheet_excel_preserved(self):
        raw = _make_valid_xlsx([
            ("Customers", [["customer_id", "name"], [1, "Alice"], [2, "Bob"]]),
            ("Orders", [["order_id", "customer_id", "amount"], [10, 1, 50], [11, 2, 75]]),
        ])
        sheets = parse_excel(raw)
        assert [name for name, _ in sheets] == ["Customers", "Orders"]
        res = execute_query('SELECT SUM("amount") AS total FROM "data"', raw, source_sheet="Orders")
        assert res["rows"] == [[125]]


# =========================================================================
# 2. P0-5 — Upload Resource Limits & CSV Column Width
# =========================================================================

class TestUploadResourceLimits:
    """Bounded chunked upload reads, pre-multipart body caps, and CSV width cap."""

    def test_validate_upload_uses_bounded_chunked_reads_and_rejects_oversized(self):
        """UploadFile.read must be called with a bounded chunk size, never unbounded,
        and must abort immediately on exceeding MAX_FILE_SIZE_MB.
        """
        max_bytes = settings.max_file_size_mb * 1024 * 1024
        chunk_sizes_requested: list[int | None] = []
        chunks_returned = 0

        class StreamingUploadFile:
            filename = "huge.csv"
            content_type = "text/csv"
            size = None  # Simulate unknown size

            async def read(self, size: int = -1) -> bytes:
                nonlocal chunks_returned
                chunk_sizes_requested.append(size)
                assert size > 0 and size <= 128 * 1024, f"Expected bounded chunk read, got size={size}"
                chunks_returned += 1
                # Return 100 chunks (would be 6.4 MiB if fully read) — must abort right past 5 MiB
                if chunks_returned <= 200:
                    return b"x" * size
                return b""

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(validate_upload(StreamingUploadFile()))  # type: ignore[arg-type]

        assert exc_info.value.status_code == 413
        assert len(chunk_sizes_requested) > 1
        # Must stop right after crossing max_bytes (never read all 200 chunks)
        assert chunks_returned < 100
        assert (chunks_returned - 1) * chunk_sizes_requested[0] <= max_bytes

    def test_pre_multipart_body_limit_rejects_oversized_content_length(self):
        """ASGI middleware returns 413 before multipart parsing when Content-Length > cap."""
        ws_id = str(uuid4())
        multipart_called = []

        test_app = FastAPI()
        test_app.add_middleware(RequestBodyLimitMiddleware)

        @test_app.post("/workspaces/{workspace_id}/files")
        async def dummy_upload(workspace_id: str, file: UploadFile):
            multipart_called.append(True)
            return {"ok": True}

        client = TestClient(test_app)
        oversized_len = (
            settings.max_file_size_mb * 1024 * 1024
            + settings.upload_multipart_overhead_bytes
            + 1024
        )
        # Send header declaring > 5 MiB + overhead; middleware rejects immediately
        resp = client.post(
            f"/workspaces/{ws_id}/files",
            content=b"short",
            headers={
                "Content-Length": str(oversized_len),
                "Content-Type": "multipart/form-data; boundary=abc",
            },
        )
        assert resp.status_code == 413
        assert multipart_called == []

    def test_pre_multipart_body_limit_rejects_chunked_stream_without_content_length(self):
        """Requests WITHOUT Content-Length (chunked streaming) are rejected with 413
        by the ASGI body limiter BEFORE multipart parsing finishes buffering.
        """
        ws_id = str(uuid4())
        endpoint_entered = []

        test_app = FastAPI()
        test_app.add_middleware(RequestBodyLimitMiddleware)

        @test_app.post("/workspaces/{workspace_id}/files")
        async def dummy_upload(workspace_id: str, file: UploadFile):
            endpoint_entered.append(True)
            return {"ok": True}

        max_body = (
            settings.max_file_size_mb * 1024 * 1024
            + settings.upload_multipart_overhead_bytes
        )
        chunks_yielded = 0

        async def _oversized_stream():
            nonlocal chunks_yielded
            yield (
                b"--boundary123\r\n"
                b'Content-Disposition: form-data; name="file"; filename="big.csv"\r\n'
                b"Content-Type: text/csv\r\n\r\n"
            )
            # Stream 256 KiB chunks beyond max_body without Content-Length
            block = b"a" * (256 * 1024)
            for _ in range(40):
                chunks_yielded += 1
                yield block
            yield b"\r\n--boundary123--\r\n"

        async def _run():
            transport = httpx.ASGITransport(app=test_app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.post(
                    f"/workspaces/{ws_id}/files",
                    content=_oversized_stream(),
                    headers={"Content-Type": "multipart/form-data; boundary=boundary123"},
                )

        resp = asyncio.run(_run())
        assert resp.status_code == 413
        assert endpoint_entered == []
        # Stopped streaming right after crossing max_body (~22 chunks of 256 KiB), not all 40
        assert chunks_yielded * (256 * 1024) <= max_body + (512 * 1024)

    def test_invalid_content_length_rejected_with_400(self):
        ws_id = str(uuid4())
        test_app = FastAPI()
        test_app.add_middleware(RequestBodyLimitMiddleware)

        @test_app.post("/workspaces/{workspace_id}/files")
        async def dummy_upload(workspace_id: str):
            return {"ok": True}

        client = TestClient(test_app)
        resp = client.post(
            f"/workspaces/{ws_id}/files",
            content=b"abc",
            headers={"Content-Length": "not-a-number"},
        )
        assert resp.status_code == 400
        assert "Content-Length" in resp.json()["detail"]

    def test_valid_upload_within_5mb_plus_multipart_overhead_allowed(self):
        ws_id = str(uuid4())
        test_app = FastAPI()
        test_app.add_middleware(RequestBodyLimitMiddleware)

        @test_app.post("/workspaces/{workspace_id}/files")
        async def dummy_upload(workspace_id: str, file: UploadFile):
            raw, ext = await validate_upload(file)
            return {"bytes": len(raw), "ext": ext}

        client = TestClient(test_app)
        # Exactly 5 MiB file payload + multipart framing overhead -> succeeds!
        exact_5mb_csv = b"a,b\n" + (b"1,2\n" * ((5 * 1024 * 1024 - 4) // 4))
        assert len(exact_5mb_csv) == 5 * 1024 * 1024
        resp = client.post(
            f"/workspaces/{ws_id}/files",
            files={"file": ("exact5mb.csv", exact_5mb_csv, "text/csv")},
        )
        assert resp.status_code == 200
        assert resp.json()["bytes"] == 5 * 1024 * 1024

    def test_excessive_csv_width_rejected_before_pandas_across_all_paths(self):
        """A CSV with > 500 columns is rejected BEFORE pd.read_csv in ingestion,
        query execution, and relationship detection.
        """
        wide_header = ",".join(f"c{i}" for i in range(501))
        wide_row = ",".join("1" for _ in range(501))
        wide_csv = f"{wide_header}\n{wide_row}\n".encode("utf-8")

        # 1. Ingestion (parse_csv) rejects before pandas.read_csv
        with patch("app.ingestion.parser.pd.read_csv") as spy_read:
            with pytest.raises(HTTPException) as exc_info:
                parse_csv(wide_csv)
            assert exc_info.value.status_code == 413
            assert "column count" in exc_info.value.detail.lower()
            spy_read.assert_not_called()

        # 2. Query execution rejects with FileLoadError before pandas.read_csv
        with patch("app.execution.duckdb_backend.pd.read_csv") as spy_read:
            with pytest.raises(FileLoadError, match="column count"):
                execute_query('SELECT * FROM "data"', wide_csv)
            spy_read.assert_not_called()

        # 3. Relationship detection returns (None, False) before pandas.read_csv
        with patch("app.catalog.relationship_detection.pd.read_csv") as spy_read:
            df, trunc = _parse_bounded_csv_columns(wide_csv, {"c0"}, max_complete_rows=100)
            assert df is None
            assert trunc is False
            spy_read.assert_not_called()


# =========================================================================
# 3. P0-6 — DuckDB Resource Controls
# =========================================================================

class TestDuckDBResourceControls:
    """Memory, threads, external access, extensions, bounded fetch, join cap, timeout."""

    def test_hardened_connection_settings_and_external_access_blocked(self):
        con = _create_hardened_connection(memory_limit_mb=256, threads=1)
        try:
            assert con.execute("SELECT current_setting('threads')").fetchone()[0] == 1
            assert con.execute("SELECT current_setting('enable_external_access')").fetchone()[0] is False
            assert con.execute("SELECT current_setting('autoinstall_known_extensions')").fetchone()[0] is False
            assert con.execute("SELECT current_setting('autoload_known_extensions')").fetchone()[0] is False
            assert con.execute("SELECT current_setting('allow_unsigned_extensions')").fetchone()[0] is False
            assert con.execute("SELECT current_setting('allow_community_extensions')").fetchone()[0] is False
            assert con.execute("SELECT current_setting('lock_configuration')").fetchone()[0] is True

            # External filesystem access blocked at DuckDB engine level
            with pytest.raises(duckdb.PermissionException):
                con.execute("SELECT * FROM read_csv_auto('some_file.csv')")

            # Runtime reconfiguration blocked by lock_configuration=True
            with pytest.raises(duckdb.InvalidInputException):
                con.execute("SET enable_external_access = true")
        finally:
            con.close()

    def test_bounded_result_fetching_and_explicit_truncation(self):
        """Query returning > max_returned_rows is truncated via fetchmany and marked explicit."""
        header = "id,val\n"
        body = "".join(f"{i},{i * 2}\n" for i in range(1, 1501))
        csv_1500 = (header + body).encode("utf-8")

        # Default cap = 1000 rows
        res = execute_query('SELECT * FROM "data"', csv_1500)
        assert len(res["rows"]) == 1_000
        assert res["truncated"] is True
        assert res["max_returned_rows"] == 1_000

        # Exact boundary (1000 rows with cap=1000) is NOT truncated
        res_exact = execute_query('SELECT * FROM "data" LIMIT 1000', csv_1500)
        assert len(res_exact["rows"]) == 1_000
        assert res_exact.get("truncated", False) is False

        # HTTP endpoint surfaces explicit truncation without breaking QueryResponse shape
        ws_id = str(uuid4())
        table_id = str(uuid4())
        file_id = str(uuid4())
        digest = hashlib.sha256(csv_1500).hexdigest()
        file_row = {
            "id": file_id,
            "workspace_id": ws_id,
            "filename": "big.csv",
            "content_hash": digest,
            "storage_path": f"{ws_id}/{digest}/big.csv",
            "state": "READY",
        }
        table_row = {
            "id": table_id,
            "workspace_id": ws_id,
            "file_id": file_id,
            "name": "big",
            "source_sheet": None,
            "columns": [
                {"name": "id", "data_type": "integer"},
                {"name": "val", "data_type": "integer"},
            ],
        }
        mock_rls = MagicMock()
        files_tbl = MagicMock()
        (
            files_tbl.select.return_value.eq.return_value.eq.return_value
            .maybe_single.return_value.execute.return_value
        ).data = file_row
        other_tbl = MagicMock()
        other_tbl.select.return_value.eq.return_value.order.return_value.execute.return_value.data = []
        other_tbl.select.return_value.eq.return_value.execute.return_value.data = []
        mock_rls.table.side_effect = lambda t: files_tbl if t == "files" else other_tbl

        app = FastAPI()
        app.include_router(query_router)
        app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=str(uuid4()), jwt="jwt")
        client = TestClient(app)

        with (
            patch("app.api.query.get_table_with_columns", return_value=table_row),
            patch("app.core.supabase_client.rls_client", return_value=mock_rls),
            patch("app.api.query.fetch_file", return_value=csv_1500),
            patch("app.api.query.plan_query", return_value={
                "ir_version": "1.2",
                "kind": "structured",
                "source": "big",
                "operation": "preview",
                "confidence": 0.95,
            }),
        ):
            resp = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "show all rows", "table_id": table_id},
            )
        assert resp.status_code == 200
        payload = resp.json()
        assert len(payload["rows"]) == 1_000
        assert payload["truncated"] is True
        assert payload["max_returned_rows"] == 1_000
        assert resp.headers.get("X-Result-Truncated") == "true"

    def test_join_limit_enforced_at_3_across_ir_safety_compiler_and_executor(self):
        ws_id = str(uuid4())
        # 5 tables -> 4 joins (exceeds max_query_joins=3), while 3 joins (4 tables) passes
        auth_tables = [
            {
                "id": str(uuid4()),
                "workspace_id": ws_id,
                "name": f"t{i}",
                "columns": [{"name": "k", "data_type": "integer", "workspace_id": ws_id}],
            }
            for i in range(5)
        ]

        three_join_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "t0",
            "joins": [
                {"left": "t0", "right": "t1", "left_column": "k", "right_column": "k", "join_type": "inner"},
                {"left": "t1", "right": "t2", "left_column": "k", "right_column": "k", "join_type": "inner"},
                {"left": "t2", "right": "t3", "left_column": "k", "right_column": "k", "join_type": "inner"},
            ],
            "operation": "preview",
            "dimensions": ["t0.k"],
        }
        # 3 joins succeeds across all 3 validators/compiler
        validate_ir(three_join_ir)
        assert validate_join_safety(three_join_ir, workspace_id=ws_id, authorized_tables=auth_tables) == [
            "t0", "t1", "t2", "t3",
        ]
        sql3 = compile_ir(three_join_ir)
        assert sql3.count("INNER JOIN") == 3

        four_join_ir = {
            **three_join_ir,
            "joins": three_join_ir["joins"] + [
                {"left": "t3", "right": "t4", "left_column": "k", "right_column": "k", "join_type": "inner"},
            ],
        }

        # 1. IR validator rejects 4 joins
        with pytest.raises(IRValidationError, match="maximum allowed limit of 3"):
            validate_ir(four_join_ir)

        # 2. Join safety validator rejects 4 joins
        with pytest.raises(JoinSafetyError) as js_exc:
            validate_join_safety(four_join_ir, workspace_id=ws_id, authorized_tables=auth_tables)
        assert js_exc.value.reason_code == "too_many_joins"

        # 3. Compiler rejects 4 joins
        with pytest.raises(JoinCompilationError, match="maximum allowed limit of 3"):
            compile_ir(four_join_ir)

        # 4. Multi-table executor rejects 4 joins / 5 tables
        tiny_csv = b"k\n1\n2\n"
        sql4 = (
            'SELECT "t0"."k" FROM "t0" '
            'INNER JOIN "t1" ON "t0"."k" = "t1"."k" '
            'INNER JOIN "t2" ON "t1"."k" = "t2"."k" '
            'INNER JOIN "t3" ON "t2"."k" = "t3"."k" '
            'INNER JOIN "t4" ON "t3"."k" = "t4"."k"'
        )
        with pytest.raises(ComplexityCapError, match="3 joins"):
            execute_multi_table_query(
                sql4,
                {f"t{i}": TableSource(tiny_csv) for i in range(5)},
            )

    def test_timeout_cancellation_and_connection_cleanup(self):
        """A long-running query times out cleanly, interrupts DuckDB, closes the
        connection exactly once, and raises QueryTimeoutError (subclass of ComplexityCapError).
        """
        csv_bytes = b"x\n1\n2\n"
        # Heavy cross-join over range() that takes many seconds unless interrupted
        slow_sql = (
            "SELECT COUNT(*) FROM range(50000) a, range(50000) b "
            "WHERE (a.range + b.range) % 7 = 0"
        )

        close_calls = []
        orig_factory = _create_hardened_connection

        def _tracking_factory(**kw):
            con = orig_factory(**kw)

            class _ProxyCon:
                def __init__(self, inner):
                    self._inner = inner

                def register(self, *a, **k):
                    return self._inner.register(*a, **k)

                def execute(self, *a, **k):
                    return self._inner.execute(*a, **k)

                def interrupt(self):
                    return self._inner.interrupt()

                def close(self):
                    close_calls.append(True)
                    return self._inner.close()

            return _ProxyCon(con)

        with patch("app.execution.duckdb_backend._create_hardened_connection", side_effect=_tracking_factory):
            t0 = time.monotonic()
            with pytest.raises(QueryTimeoutError):
                execute_query(slow_sql, csv_bytes, timeout_seconds=0.15)
            elapsed = time.monotonic() - t0

        assert elapsed < 3.0
        # Give worker a tiny moment if cleanup was handed off
        deadline = time.monotonic() + 2.0
        while not close_calls and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(close_calls) == 1


# =========================================================================
# 4. P0-7 — Concurrency Controls, Cancellation Safety & Groq Configuration
# =========================================================================

class TestConcurrencyAndGroqControls:
    """Bounded heavy concurrency, no premature release on cancel, /health liveness, Groq bounds."""

    def test_heavy_limiter_bounds_concurrency_and_releases_on_error(self):
        limiter = HeavyOperationLimiter(max_concurrent=2, acquire_timeout_seconds=0.15)
        started_1 = threading.Event()
        started_2 = threading.Event()
        release_all = threading.Event()

        def _block(ev: threading.Event, should_fail: bool = False) -> str:
            ev.set()
            release_all.wait(timeout=5.0)
            if should_fail:
                raise ValueError("simulated worker failure")
            return "ok"

        async def _scenario():
            t1 = asyncio.create_task(limiter.run(_block, started_1, True))
            t2 = asyncio.create_task(limiter.run(_block, started_2, False))

            # Wait until both heavy slots are genuinely occupied
            while not (started_1.is_set() and started_2.is_set()):
                await asyncio.sleep(0.01)
            assert limiter.active_count == 2

            # 3rd concurrent heavy op must hit saturation timeout
            with pytest.raises(ConcurrencyLimitExceededError):
                await limiter.run(lambda: "third")

            # Unblock both workers (one fails, one succeeds) -> both slots released
            release_all.set()
            with pytest.raises(ValueError, match="simulated worker failure"):
                await t1
            assert await t2 == "ok"
            assert limiter.active_count == 0

            # Subsequent operation succeeds cleanly
            assert await limiter.run(lambda: "recovered") == "recovered"
            assert limiter.active_count == 0

        asyncio.run(_scenario())

    def test_cancellation_does_not_release_slot_prematurely_while_worker_runs(self):
        """If a caller cancels while its synchronous worker is still executing,
        capacity MUST remain held until the background thread actually finishes.
        """
        limiter = HeavyOperationLimiter(max_concurrent=1, acquire_timeout_seconds=0.1)
        worker_started = threading.Event()
        allow_worker_exit = threading.Event()
        worker_exited = threading.Event()

        def _slow_sync_work() -> str:
            worker_started.set()
            try:
                allow_worker_exit.wait(timeout=5.0)
                return "done"
            finally:
                worker_exited.set()

        async def _scenario():
            task = asyncio.create_task(limiter.run(_slow_sync_work))
            while not worker_started.is_set():
                await asyncio.sleep(0.01)
            assert limiter.active_count == 1

            # Cancel the awaiting coroutine (simulating HTTP client disconnect)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            # Worker is STILL running -> slot MUST STILL BE HELD!
            assert not worker_exited.is_set()
            assert limiter.active_count == 1
            with pytest.raises(ConcurrencyLimitExceededError):
                await limiter.run(lambda: "must-not-sneak-in")

            # Now let the background worker finish -> slot MUST be released!
            allow_worker_exit.set()
            while not worker_exited.is_set():
                await asyncio.sleep(0.01)
            # Tiny yield for worker's finally block to release slot
            for _ in range(50):
                if limiter.active_count == 0:
                    break
                await asyncio.sleep(0.01)
            assert limiter.active_count == 0
            assert await limiter.run(lambda: "after-cleanup") == "after-cleanup"

        asyncio.run(_scenario())

    def test_health_remains_responsive_while_heavy_slots_are_saturated(self):
        """Even while 2 heavy query operations block worker threads and a 3rd gets 503,
        GET /health responds immediately on the event loop with HTTP 200.
        """
        started = [threading.Event(), threading.Event()]
        unblock = threading.Event()
        call_idx = 0
        idx_lock = threading.Lock()

        def _blocking_query_pipeline(**kwargs):
            nonlocal call_idx
            with idx_lock:
                my_idx = call_idx
                call_idx += 1
            if my_idx < len(started):
                started[my_idx].set()
            unblock.wait(timeout=5.0)
            return {
                "columns": ["c"],
                "rows": [[1]],
                "sql": 'SELECT 1 AS "c"',
                "confidence": 0.95,
                "ir": None,
                "repaired": False,
                "truncated": False,
                "max_returned_rows": None,
            }

        ws_id = str(uuid4())
        table_id = str(uuid4())
        tight_limiter = HeavyOperationLimiter(max_concurrent=2, acquire_timeout_seconds=0.15)

        async def _scenario():
            main_app.dependency_overrides[require_user] = lambda: CurrentUser(
                user_id=str(uuid4()), jwt="jwt"
            )
            try:
                with (
                    patch("app.api.query.heavy_op_limiter", tight_limiter),
                    patch("app.api.query._execute_query_pipeline_sync", side_effect=_blocking_query_pipeline),
                ):
                    transport = httpx.ASGITransport(app=main_app)
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        q1 = asyncio.create_task(
                            client.post(
                                f"/workspaces/{ws_id}/query",
                                json={"question": "count rows", "table_id": table_id},
                            )
                        )
                        q2 = asyncio.create_task(
                            client.post(
                                f"/workspaces/{ws_id}/query",
                                json={"question": "count rows", "table_id": table_id},
                            )
                        )
                        while not (started[0].is_set() and started[1].is_set()):
                            await asyncio.sleep(0.01)

                        # /health must return 200 immediately while both slots are blocked
                        t0 = time.monotonic()
                        health_resp = await client.get("/health")
                        health_elapsed = time.monotonic() - t0
                        assert health_resp.status_code == 200
                        assert health_resp.json()["status"] == "ok"
                        assert health_elapsed < 0.5

                        # 3rd heavy query receives 503 + Retry-After
                        q3_resp = await client.post(
                            f"/workspaces/{ws_id}/query",
                            json={"question": "count rows", "table_id": table_id},
                        )
                        assert q3_resp.status_code == 503
                        assert "Retry-After" in q3_resp.headers

                        # Unblock q1 & q2 -> both succeed
                        unblock.set()
                        r1, r2 = await asyncio.gather(q1, q2)
                        assert r1.status_code == 200
                        assert r2.status_code == 200
            finally:
                unblock.set()
                main_app.dependency_overrides.clear()

        asyncio.run(_scenario())

    @patch("app.llm.adapters.groq_adapter.fetch_key_for_llm")
    @patch("app.llm.adapters.groq_adapter.OpenAI")
    def test_groq_adapter_applies_timeout_retries_max_tokens_and_preserves_ir(
        self, mock_openai_cls, mock_fetch
    ):
        """GroqAdapter configures timeout=30s, max_retries=2, max_tokens=2048,
        closes client, and preserves valid structured multi-table IR planning.
        """
        mock_fetch.return_value = ("gsk_secret_user_key_12345", None)
        mock_client = MagicMock()
        mock_openai_cls.return_value = mock_client

        ir_payload = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "orders",
            "joins": [{
                "left": "orders",
                "right": "customers",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "inner",
                "relationship_confidence": 0.95,
            }],
            "operation": "aggregation",
            "metrics": [{"column": "orders.amount", "aggregation": "SUM", "alias": "total"}],
            "group_by": ["customers.region"],
            "confidence": 0.94,
        }
        completion = MagicMock()
        choice = MagicMock()
        choice.message.content = json.dumps(ir_payload)
        choice.finish_reason = "stop"
        completion.choices = [choice]
        completion.usage.prompt_tokens = 120
        completion.usage.completion_tokens = 85
        mock_client.chat.completions.create.return_value = completion

        result = plan_query(
            user_id="user-byok-1",
            question="total amount by region",
            table_name="orders",
            columns_description="order_id (integer), customer_id (integer), amount (float)",
            related_tables=[{
                "name": "customers",
                "columns": [
                    {"name": "customer_id", "data_type": "integer"},
                    {"name": "region", "data_type": "text"},
                ],
            }],
            relationships=[{
                "source_table": "orders",
                "source_column": "customer_id",
                "target_table": "customers",
                "target_column": "customer_id",
                "confidence": 0.95,
                "confirmed": False,
                "detection_method": "value_overlap",
            }],
        )

        assert result == ir_payload
        init_kwargs = mock_openai_cls.call_args.kwargs
        assert init_kwargs["timeout"] == 30.0
        assert init_kwargs["max_retries"] == 2
        assert init_kwargs["api_key"] == "gsk_secret_user_key_12345"

        create_kwargs = mock_client.chat.completions.create.call_args.kwargs
        assert create_kwargs["max_tokens"] == 2048
        assert create_kwargs["response_format"] == {"type": "json_object"}
        mock_client.close.assert_called_once()

    @patch("app.llm.adapters.groq_adapter.fetch_key_for_llm")
    @patch("app.llm.adapters.groq_adapter.OpenAI")
    def test_groq_errors_are_sanitized_and_never_leak_raw_body_or_key(
        self, mock_openai_cls, mock_fetch, caplog
    ):
        from openai import APIStatusError, APITimeoutError

        mock_fetch.return_value = ("gsk_super_secret_token", None)
        mock_client = MagicMock()
        mock_openai_cls.return_value = mock_client

        # 1. Timeout error
        mock_client.chat.completions.create.side_effect = APITimeoutError(request=MagicMock())
        adapter = GroqAdapter()
        with pytest.raises(LLMProviderError, match="timed out"):
            adapter.generate(user_id="u1", purpose="planner", messages=[{"role": "user", "content": "hi"}])

        # 2. APIStatusError with sensitive raw body must NOT leak into exception or logs
        fake_resp = MagicMock()
        fake_resp.status_code = 500
        fake_resp.headers = {}
        raw_secret_body = {"error": {"message": "SENSITIVE_PROVIDER_INTERNALS_gsk_super_secret_token"}}
        mock_client.chat.completions.create.side_effect = APIStatusError(
            message="SENSITIVE_PROVIDER_INTERNALS_gsk_super_secret_token",
            response=fake_resp,
            body=raw_secret_body,
        )
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(LLMProviderError) as exc_info:
                adapter.generate(user_id="u1", purpose="planner", messages=[{"role": "user", "content": "hi"}])

        assert "SENSITIVE_PROVIDER_INTERNALS" not in str(exc_info.value)
        assert "gsk_super_secret_token" not in str(exc_info.value)
        logs = "\n".join(r.getMessage() for r in caplog.records)
        assert "SENSITIVE_PROVIDER_INTERNALS" not in logs
        assert "gsk_super_secret_token" not in logs


# =========================================================================
# 5. P0-8 — Lightweight Bounded Thread-Safe In-Memory Rate Limiting
# =========================================================================

class TestRateLimiting:
    """Per-user limits, pre-auth IP limits, spoofed header rejection, expiry, bounded state."""

    def test_sliding_window_expiry_and_bounded_bucket_memory(self):
        now = [1000.0]
        limiter = BoundedInMemoryRateLimiter(max_buckets=10, clock=lambda: now[0])

        # First 3 hits allowed, 4th denied with Retry-After
        for _ in range(3):
            dec = limiter.check_and_record("query", "user-1", limit=3, window_seconds=60)
            assert dec.allowed is True
        denied = limiter.check_and_record("query", "user-1", limit=3, window_seconds=60)
        assert denied.allowed is False
        assert denied.retry_after_seconds == 60

        # Advance clock past window -> expired entries cleared and capacity restored
        now[0] += 61.0
        after_expiry = limiter.check_and_record("query", "user-1", limit=3, window_seconds=60)
        assert after_expiry.allowed is True

        # Flood 50 distinct keys -> bucket_count NEVER exceeds max_buckets=10
        for i in range(50):
            limiter.check_and_record("auth_fail", f"10.0.0.{i}", limit=30, window_seconds=60)
        assert limiter.bucket_count <= 10

    def test_thread_safety_under_concurrent_hits(self):
        limiter = BoundedInMemoryRateLimiter(max_buckets=100)
        results: list[bool] = []
        res_lock = threading.Lock()
        barrier = threading.Barrier(20)

        def _hit():
            barrier.wait()
            dec = limiter.check_and_record("query", "shared-user", limit=10, window_seconds=60)
            with res_lock:
                results.append(dec.allowed)

        threads = [threading.Thread(target=_hit) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert results.count(True) == 10
        assert results.count(False) == 10

    def test_spoofed_forwarded_headers_ignored_by_default_and_trusted_proxy_works(self):
        def _fake_request(peer_host: str, xff: str | None = None, x_real_ip: str | None = None):
            req = MagicMock()
            req.client = MagicMock(host=peer_host)
            headers = {}
            if xff is not None:
                headers["x-forwarded-for"] = xff
            if x_real_ip is not None:
                headers["x-real-ip"] = x_real_ip
            req.headers = headers
            return req

        # Default (TRUSTED_PROXY_CIDRS empty): X-Forwarded-For and X-Real-IP are IGNORED
        req = _fake_request("203.0.113.5", xff="1.1.1.1, 2.2.2.2", x_real_ip="8.8.8.8")
        assert extract_client_ip(req, trusted_proxy_cidrs="") == "203.0.113.5"

        # Untrusted peer with configured proxy CIDR: still ignores spoofed XFF
        assert extract_client_ip(req, trusted_proxy_cidrs="10.0.0.0/8") == "203.0.113.5"

        # Trusted proxy peer: walks right-to-left skipping trusted hops, resists left-side spoofing!
        proxied_req = _fake_request(
            "10.0.0.2",
            xff="198.51.100.99, 198.51.100.42, 10.0.0.1",
        )
        assert extract_client_ip(proxied_req, trusted_proxy_cidrs="10.0.0.0/8") == "198.51.100.42"

    def test_query_rate_limit_and_user_isolation(self):
        """15 queries/min per authenticated user; 16th returns 429 + Retry-After;
        a second user is unaffected.
        """
        ws_id = str(uuid4())
        table_id = str(uuid4())
        user_a = str(uuid4())
        user_b = str(uuid4())
        active_user = [user_a]

        app = FastAPI()
        app.include_router(query_router)
        app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=active_user[0], jwt="jwt")
        client = TestClient(app)

        # Write-intent question hits 400 fast without DB/LLM, AFTER query rate limit!
        for _ in range(15):
            r = client.post(
                f"/workspaces/{ws_id}/query",
                json={"question": "delete all rows", "table_id": table_id},
            )
            assert r.status_code == 400

        # 16th query from user_a gets 429 + Retry-After
        r16 = client.post(
            f"/workspaces/{ws_id}/query",
            json={"question": "delete all rows", "table_id": table_id},
        )
        assert r16.status_code == 429
        assert int(r16.headers["Retry-After"]) >= 1

        # user_b is isolated and NOT rate limited
        active_user[0] = user_b
        r_b = client.post(
            f"/workspaces/{ws_id}/query",
            json={"question": "delete all rows", "table_id": table_id},
        )
        assert r_b.status_code == 400

    def test_upload_and_mutation_rate_limits(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())

        app = FastAPI()
        app.include_router(files_router)
        app.include_router(workspaces_router, prefix="/workspaces")
        app.include_router(me_router)
        app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=user_id, jwt="jwt")
        client = TestClient(app)

        # Upload limit: 10/min (mock workspace not found -> 404 after rate limit check)
        mock_rls = MagicMock()
        mock_rls.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
        with patch("app.api.files.rls_client", return_value=mock_rls):
            for _ in range(10):
                r = client.post(
                    f"/workspaces/{ws_id}/files",
                    files={"file": ("a.csv", b"x\n1\n", "text/csv")},
                )
                assert r.status_code == 404
            r11 = client.post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("a.csv", b"x\n1\n", "text/csv")},
            )
            assert r11.status_code == 429
            assert int(r11.headers["Retry-After"]) >= 1

        # Mutation limit: 20/min shared across workspace & Groq key mutations
        with (
            patch("app.api.me.store_key"),
            patch("app.api.me.delete_key"),
        ):
            for i in range(20):
                if i % 2 == 0:
                    r = client.post("/me/groq-key", json={"api_key": "gsk_test"})
                    assert r.status_code == 200
                else:
                    r = client.delete("/me/groq-key")
                    assert r.status_code == 204
            r21 = client.post("/me/groq-key", json={"api_key": "gsk_test"})
            assert r21.status_code == 429
            assert int(r21.headers["Retry-After"]) >= 1

    def test_pre_auth_ip_rate_limit_ignores_spoofed_xff_and_preserves_health(self):
        """30 invalid/missing auth attempts per IP trigger 429 + Retry-After,
        ignore spoofed X-Forwarded-For, stop calling Supabase Auth once blocked,
        and leave /health completely unaffected (200).
        """
        main_app.dependency_overrides.clear()
        client = TestClient(main_app)

        mock_svc = MagicMock()
        mock_svc.auth.get_user.side_effect = ValueError("bad token")

        with patch("app.core.security.service_client", return_value=mock_svc):
            for i in range(30):
                # Rotate spoofed X-Forwarded-For on every single request — must be ignored!
                resp = client.get(
                    "/auth-test",
                    headers={
                        "Authorization": "Bearer invalid-token",
                        "X-Forwarded-For": f"198.51.100.{i + 1}",
                        "X-Real-IP": f"203.0.113.{i + 1}",
                    },
                )
                assert resp.status_code == 401

            calls_before_block = mock_svc.auth.get_user.call_count
            assert calls_before_block == 30

            # 31st attempt returns 429 + Retry-After BEFORE calling Supabase Auth!
            blocked = client.get(
                "/auth-test",
                headers={
                    "Authorization": "Bearer invalid-token",
                    "X-Forwarded-For": "198.51.100.250",
                },
            )
            assert blocked.status_code == 429
            assert int(blocked.headers["Retry-After"]) >= 1
            assert mock_svc.auth.get_user.call_count == calls_before_block

        # /health must remain 200 even after IP is auth-rate-limited
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

    def test_uvicorn_default_proxy_headers_cannot_bypass_auth_rate_limit(self):
        """Regression test for smoke test E: even if Uvicorn is started without
        `--no-proxy-headers` (wrapping the app in ProxyHeadersMiddleware with
        default trusted_hosts='127.0.0.1'), 31 sequential localhost requests
        rotating X-Forwarded-For 192.0.2.1..31 must still hit HTTP 429 + Retry-After
        on request 31 without calling Supabase Auth on request 31, while /health
        remains 200. Also verifies --no-proxy-headers preserves 127.0.0.1 verbatim.
        """
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

        main_app.dependency_overrides.clear()

        async def _run_case(asgi_app):
            rate_limiter.reset()
            mock_svc = MagicMock()
            mock_svc.auth.get_user.side_effect = ValueError("bad token")
            transport = httpx.ASGITransport(app=asgi_app, client=("127.0.0.1", 50000))
            with patch("app.core.security.service_client", return_value=mock_svc):
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://localhost:8000"
                ) as client:
                    statuses = []
                    last_resp = None
                    for i in range(1, 32):
                        last_resp = await client.get(
                            "/auth-test",
                            headers={
                                "Authorization": "Bearer invalid-test-token",
                                "X-Forwarded-For": f"192.0.2.{i}",
                            },
                        )
                        statuses.append(last_resp.status_code)
                    health_resp = await client.get("/health")
            return statuses, last_resp, mock_svc.auth.get_user.call_count, health_resp

        # 1. Under Uvicorn's default ProxyHeadersMiddleware(trusted_hosts="127.0.0.1")
        wrapped = ProxyHeadersMiddleware(main_app, trusted_hosts="127.0.0.1")
        statuses_w, resp31_w, supa_calls_w, health_w = asyncio.run(_run_case(wrapped))
        assert statuses_w[:30] == [401] * 30
        assert statuses_w[30] == 429
        assert resp31_w is not None and int(resp31_w.headers["Retry-After"]) >= 1
        assert supa_calls_w == 30
        assert health_w.status_code == 200

        # 2. Under Uvicorn --no-proxy-headers (unwrapped ASGI app)
        statuses_u, resp31_u, supa_calls_u, health_u = asyncio.run(_run_case(main_app))
        assert statuses_u[:30] == [401] * 30
        assert statuses_u[30] == 429
        assert resp31_u is not None and int(resp31_u.headers["Retry-After"]) >= 1
        assert supa_calls_u == 30
        assert health_u.status_code == 200
