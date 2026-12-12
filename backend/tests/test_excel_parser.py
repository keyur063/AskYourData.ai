"""
Tests for P2.1.2 — Excel multi-sheet ingestion.

Accept criteria:
  - A 3-sheet workbook produces 3 DataFrames, correctly named and schema-inferred.
  - A workbook with a hidden sheet skips it (no error, no silent data in result).
  - A workbook with merged header cells parses without silent data loss.
  - A workbook with blank leading rows (offset header) finds the header correctly.
  - A blank sheet is skipped; a workbook where ALL sheets are blank raises 400.
  - _derive_table_name and _slugify produce correct logical table names.

All fixture Excel files are built in-memory with openpyxl — no files on disk.
"""
from __future__ import annotations

import io

import openpyxl
import pandas as pd
import pytest
from fastapi import HTTPException

from app.ingestion.excel_parser import parse_excel, _find_header_row
from app.api.files import _derive_table_name, _slugify


# ---------------------------------------------------------------------------
# Helpers — build in-memory .xlsx bytes
# ---------------------------------------------------------------------------

def _make_workbook(*sheets: tuple[str, list[list]]) -> bytes:
    """Create an in-memory .xlsx with the given sheets.

    Each sheet is (name, list_of_rows) where rows are lists of cell values.
    """
    wb = openpyxl.Workbook()
    wb.remove(wb.active)  # remove the default empty sheet
    for sheet_name, rows in sheets:
        ws = wb.create_sheet(title=sheet_name)
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_workbook_with_hidden(*sheets: tuple[str, list[list], bool]) -> bytes:
    """Like _make_workbook but accepts (name, rows, is_hidden) tuples."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for sheet_name, rows, hidden in sheets:
        ws = wb.create_sheet(title=sheet_name)
        if hidden:
            ws.sheet_state = "hidden"
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Happy-path: 3-sheet workbook
# ---------------------------------------------------------------------------

class TestThreeSheetWorkbook:
    """A 3-sheet workbook produces 3 DataFrames."""

    def _build(self) -> bytes:
        return _make_workbook(
            ("Employees", [
                ["id", "name", "dept_id"],
                [1, "Alice", 10],
                [2, "Bob", 20],
                [3, "Carol", 10],
            ]),
            ("Departments", [
                ["dept_id", "dept_name"],
                [10, "Engineering"],
                [20, "Marketing"],
            ]),
            ("Salaries", [
                ["emp_id", "salary"],
                [1, 90000],
                [2, 75000],
                [3, 95000],
            ]),
        )

    def test_returns_three_sheets(self):
        sheets = parse_excel(self._build())
        assert len(sheets) == 3

    def test_sheet_names_correct(self):
        sheets = parse_excel(self._build())
        names = [name for name, _ in sheets]
        assert names == ["Employees", "Departments", "Salaries"]

    def test_employees_shape(self):
        sheets = parse_excel(self._build())
        _, df = sheets[0]
        assert list(df.columns) == ["id", "name", "dept_id"]
        assert len(df) == 3

    def test_departments_shape(self):
        sheets = parse_excel(self._build())
        _, df = sheets[1]
        assert list(df.columns) == ["dept_id", "dept_name"]
        assert len(df) == 2

    def test_salaries_shape(self):
        sheets = parse_excel(self._build())
        _, df = sheets[2]
        assert list(df.columns) == ["emp_id", "salary"]
        assert len(df) == 3

    def test_dataframes_are_not_empty(self):
        sheets = parse_excel(self._build())
        for _, df in sheets:
            assert not df.empty


# ---------------------------------------------------------------------------
# Hidden sheet — skipped, not an error
# ---------------------------------------------------------------------------

class TestHiddenSheet:
    """Hidden sheets are silently skipped."""

    def test_hidden_sheet_not_returned(self):
        raw = _make_workbook_with_hidden(
            ("Visible", [["col_a", "col_b"], [1, 2], [3, 4]], False),
            ("Secret", [["x", "y"], [99, 100]], True),
        )
        sheets = parse_excel(raw)
        names = [n for n, _ in sheets]
        assert "Secret" not in names
        assert "Visible" in names
        assert len(sheets) == 1

    def test_visible_sheet_data_intact(self):
        raw = _make_workbook_with_hidden(
            ("Visible", [["a", "b"], [10, 20]], False),
            ("Hidden", [["x"], [1]], True),
        )
        sheets = parse_excel(raw)
        _, df = sheets[0]
        assert list(df.columns) == ["a", "b"]
        assert df["a"].iloc[0] == 10

    def test_all_visible_but_blank_raises_400(self):
        """If all visible sheets are blank, parse_excel raises 400."""
        # openpyxl requires at least one visible sheet to save,
        # so we use a visible-but-empty sheet to trigger the 400 path.
        raw = _make_workbook(
            ("Sheet1", []),  # visible, but empty → skipped by parser
            ("Sheet2", []),  # visible, but empty → skipped by parser
        )
        with pytest.raises(HTTPException) as exc_info:
            parse_excel(raw)
        assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# Merged header cells
# ---------------------------------------------------------------------------

class TestMergedCells:
    """Merged header cells are forward-filled without data loss."""

    def test_merged_header_forward_filled(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "MergedHeader"
        # Write headers: "region" spans cols A-B (merged), "value" in col C
        ws["A1"] = "region"
        ws["B1"] = None   # merged — will be forward-filled
        ws["C1"] = "value"
        ws.merge_cells("A1:B1")
        ws.append(["North", "West", 42])
        ws.append(["East", "South", 17])

        buf = io.BytesIO()
        wb.save(buf)
        raw = buf.getvalue()

        sheets = parse_excel(raw)
        assert len(sheets) == 1
        _, df = sheets[0]
        # After forward-fill, both A and B should have "region"
        assert "region" in df.columns
        assert "value" in df.columns
        # No data loss — both rows returned
        assert len(df) == 2

    def test_merged_data_cells_preserved(self):
        """Merged data cells (not just header) keep their value."""
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "DataMerge"
        ws.append(["category", "amount"])
        ws.append(["Electronics", 500])
        ws.append(["Electronics", 300])
        # Merge the two "Electronics" cells in col A
        ws.merge_cells("A2:A3")

        buf = io.BytesIO()
        wb.save(buf)
        raw = buf.getvalue()

        sheets = parse_excel(raw)
        _, df = sheets[0]
        assert len(df) == 2
        # Both rows should have "Electronics" (un-merged and copied)
        assert all(v == "Electronics" for v in df["category"])


# ---------------------------------------------------------------------------
# Offset / blank leading rows (header detection)
# ---------------------------------------------------------------------------

class TestOffsetHeader:
    """parse_excel finds the header even with blank rows at the top."""

    def test_two_blank_rows_before_header(self):
        raw = _make_workbook(
            ("Sheet1", [
                [None, None, None],   # blank row 1
                [None, None, None],   # blank row 2
                ["product", "qty", "price"],  # actual header
                ["Widget A", 10, 9.99],
                ["Widget B", 5, 14.99],
            ]),
        )
        sheets = parse_excel(raw)
        _, df = sheets[0]
        assert list(df.columns) == ["product", "qty", "price"]
        assert len(df) == 2

    def test_data_values_correct_after_skip(self):
        raw = _make_workbook(
            ("Sheet1", [
                [None],
                ["city", "population"],
                ["London", 9_000_000],
                ["Paris", 2_100_000],
            ]),
        )
        _, df = parse_excel(raw)[0]
        assert df["city"].iloc[0] == "London"
        assert df["population"].iloc[1] == 2_100_000

    def test_blank_row_plus_merged_title_banner_above_header(self):
        """Blank row + merged title row (e.g. A2:C2) above real header."""
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Customers"
        ws.append([None, None, None])
        ws.append(["Customer Master Data", None, None])
        ws.merge_cells("A2:C2")
        ws.append(["customer_id", "customer_name", "region"])
        ws.append(["C101", "Aarav Mehta", "West"])
        ws.append(["C102", "Diya Shah", "North"])
        ws.append(["C103", "Kabir Nair", "South"])
        ws.append(["C104", "Myra Iyer", "East"])
        ws.append(["C105", "Vihaan Rao", "West"])

        buf = io.BytesIO()
        wb.save(buf)

        sheets = parse_excel(buf.getvalue())
        assert len(sheets) == 1
        name, df = sheets[0]
        assert name == "Customers"
        assert list(df.columns) == ["customer_id", "customer_name", "region"]
        assert len(df) == 5
        assert df["customer_id"].tolist() == ["C101", "C102", "C103", "C104", "C105"]

    def test_wider_merged_title_drops_phantom_empty_columns(self):
        """A merged title spanning A2:E2 over a 3-column table does not add empty cols."""
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Report"
        ws.append([None] * 5)
        ws.append(["Quarterly Report", None, None, None, None])
        ws.merge_cells("A2:E2")
        ws.append(["id", "name", "amount"])
        ws.append([1, "Alpha", 100])
        ws.append([2, "Beta", 200])

        buf = io.BytesIO()
        wb.save(buf)

        _, df = parse_excel(buf.getvalue())[0]
        assert list(df.columns) == ["id", "name", "amount"]
        assert len(df) == 2

    def test_single_column_sheet_still_parses(self):
        """A legitimate single-column sheet does not skip its own header."""
        raw = _make_workbook(
            ("Cities", [
                ["city"],
                ["London"],
                ["Paris"],
            ]),
        )
        _, df = parse_excel(raw)[0]
        assert list(df.columns) == ["city"]
        assert len(df) == 2


# ---------------------------------------------------------------------------
# Blank sheet handling
# ---------------------------------------------------------------------------

class TestBlankSheet:
    """A blank sheet is skipped; an all-blank workbook raises 400."""

    def test_blank_sheet_skipped_others_returned(self):
        raw = _make_workbook(
            ("Real", [["a", "b"], [1, 2]]),
            ("Empty", []),  # completely blank
        )
        sheets = parse_excel(raw)
        names = [n for n, _ in sheets]
        assert "Real" in names
        assert "Empty" not in names

    def test_all_blank_raises_400(self):
        raw = _make_workbook(
            ("Sheet1", []),
            ("Sheet2", []),
        )
        with pytest.raises(HTTPException) as exc_info:
            parse_excel(raw)
        assert exc_info.value.status_code == 400

    def test_invalid_bytes_raises_400(self):
        with pytest.raises(HTTPException) as exc_info:
            parse_excel(b"this is not an xlsx file at all")
        assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# Table name derivation
# ---------------------------------------------------------------------------

class TestDeriveTableName:
    """_derive_table_name produces correct slugified logical table names."""

    def test_single_sheet_uses_stem_only(self):
        assert _derive_table_name("company", "Employees", 1) == "company"

    def test_multi_sheet_combines_stem_and_sheet(self):
        assert _derive_table_name("company", "Employees", 3) == "company_employees"

    def test_multi_sheet_slugifies_spaces(self):
        assert _derive_table_name("my report", "Sheet 1", 2) == "my_report_sheet_1"

    def test_multi_sheet_strips_specials(self):
        assert _derive_table_name("data", "Orders & Returns", 2) == "data_orders_returns"

    def test_csv_single_sheet(self):
        # CSV always passes total_sheets=1, sheet_name = file stem
        assert _derive_table_name("sales", "sales", 1) == "sales"


# ---------------------------------------------------------------------------
# Slugify
# ---------------------------------------------------------------------------

class TestSlugify:
    def test_spaces_become_underscores(self):
        assert _slugify("Sheet 1") == "sheet_1"

    def test_special_chars_removed(self):
        assert _slugify("Orders & Returns!") == "orders_returns"

    def test_already_clean(self):
        assert _slugify("employees") == "employees"

    def test_empty_returns_sheet(self):
        assert _slugify("") == "sheet"
