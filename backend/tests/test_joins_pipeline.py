"""
Comprehensive P2.3 regression tests — Joins in the Query Pipeline.

Covers:
  - P2.3.1: IR validator structured joins & guard preservation
  - P2.3.2: DuckDB INNER/LEFT join compilation, qualified columns, safe
            identifiers, handwritten SQL equivalence (CSV & multi-sheet Excel),
            relationship confidence sanity checks, complexity caps, and
            single-table execution preservation
  - P2.3.3: Join security, workspace isolation (direct & indirect cross-workspace
            rejection before privileged Storage access or DuckDB execution),
            catalog column/type validation, SH-1 Storage boundary reuse, and
            repair-loop isolation
  - P2.3.4: Multi-table planner context, single LLM call / BYOK preservation,
            ambiguous & low-confidence relationship handling, and single-table
            non-join behavior
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import duckdb
import openpyxl
import pandas as pd
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("ENCRYPTION_KEY", Fernet.generate_key().decode())
from app.core.config import Settings
import app.core.config as config_mod
if not config_mod.settings.encryption_key:
    os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    config_mod.settings = Settings()

from app.api.query import router as query_router
from app.core.security import CurrentUser, require_user
from app.execution.duckdb_backend import (
    ComplexityCapError,
    JoinCompilationError,
    TableSource,
    compile_ir,
    execute_multi_table_query,
    execute_query,
)
from app.execution.safety_validator import (
    JoinSafetyError,
    SQLSafetyError,
    validate_join_safety,
    validate_sql_safety,
)
from app.ir.validator import IRValidationError, validate_ir
from app.llm.confidence import (
    CONFIDENCE_THRESHOLD,
    FALLBACK_MESSAGE,
    JOIN_CONFIDENCE_FALLBACK_MESSAGE,
    check_confidence,
)
from app.llm.planner import format_multi_table_context, plan_query
from app.llm.repair import QueryRepairFailed, attempt_repair


# ---------------------------------------------------------------------------
# Multi-table CSV & Excel fixtures
# ---------------------------------------------------------------------------

ORDERS_CSV = b"""order_id,customer_id,product_id,amount,region
ORD-1,C1,P1,100.0,West
ORD-2,C2,P2,50.0,North
ORD-3,C1,P2,75.0,West
ORD-4,C3,P1,200.0,South
ORD-5,C99,P3,25.0,East
"""

CUSTOMERS_CSV = b"""customer_id,customer_name,region,tier
C1,Alice,West,Gold
C2,Bob,North,Silver
C3,Charlie,South,Gold
C4,Diana,East,Bronze
"""

PRODUCTS_CSV = b"""product_id,product_name,category
P1,Laptop,Hardware
P2,Mouse,Accessories
P3,Monitor,Hardware
"""


def _build_multitable_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    ws_orders = wb.create_sheet("Orders")
    ws_orders.append(["order_id", "customer_id", "amount"])
    ws_orders.append(["ORD-1", "C1", 100.0])
    ws_orders.append(["ORD-2", "C2", 50.0])
    ws_orders.append(["ORD-3", "C1", 75.0])

    # Sheet with blank row + merged title header (tests exact ingestion parity)
    ws_cust = wb.create_sheet("Customers")
    ws_cust.append([None, None, None])
    ws_cust.append(["Customer Master", None, None])
    ws_cust.merge_cells("A2:C2")
    ws_cust.append(["customer_id", "customer_name", "segment"])
    ws_cust.append(["C1", "Alice", "Enterprise"])
    ws_cust.append(["C2", "Bob", "SMB"])
    ws_cust.append(["C3", "Charlie", "Enterprise"])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


MULTITABLE_XLSX = _build_multitable_xlsx()


def _handwritten_duckdb_result(sql: str, frames: dict[str, pd.DataFrame]) -> dict[str, Any]:
    con = duckdb.connect(":memory:")
    try:
        for name, df in frames.items():
            con.register(name, df)
        cur = con.execute(sql)
        return {
            "columns": [d[0] for d in cur.description],
            "rows": [list(r) for r in cur.fetchall()],
        }
    finally:
        con.close()


def _make_query_client(user_id: str | None = None, jwt: str = "test-jwt") -> TestClient:
    app = FastAPI()
    app.include_router(query_router)
    uid = user_id or str(uuid4())
    app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=uid, jwt=jwt)
    return TestClient(app, raise_server_exceptions=False)


def _make_table_aware_rls_mock(
    *,
    files_by_id: dict[str, dict[str, Any]],
    catalog_tables: list[dict[str, Any]],
    catalog_columns: list[dict[str, Any]],
    relationships: list[dict[str, Any]],
) -> MagicMock:
    """In-memory RLS mock supporting files, catalog_tables, catalog_columns, relationships."""

    class _QueryBuilder:
        def __init__(self, table_name: str):
            self._table = table_name
            self._filters: dict[str, Any] = {}
            self._single = False

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, col: str, val: Any):
            self._filters[col] = val
            return self

        def order(self, *_args, **_kwargs):
            return self

        def maybe_single(self):
            self._single = True
            return self

        def execute(self):
            resp = MagicMock()
            if self._table == "files":
                fid = self._filters.get("id")
                ws = self._filters.get("workspace_id")
                row = files_by_id.get(fid)
                if row is not None and (ws is None or row.get("workspace_id") == ws):
                    resp.data = row if self._single else [row]
                else:
                    resp.data = None if self._single else []
                return resp

            dataset = {
                "catalog_tables": catalog_tables,
                "catalog_columns": catalog_columns,
                "relationships": relationships,
            }.get(self._table, [])

            matched = [
                r for r in dataset
                if all(r.get(k) == v for k, v in self._filters.items())
            ]
            resp.data = (matched[0] if matched else None) if self._single else matched
            return resp

    mock_rls = MagicMock()
    mock_rls.table.side_effect = lambda name: _QueryBuilder(name)
    return mock_rls


# =========================================================================
# P2.3.1 — IR validator join validation
# =========================================================================

class TestP231IRValidatorJoins:
    """P2.3.1: valid structured joins pass; malformed/unsupported joins fail."""

    def test_valid_inner_and_left_joins_pass(self):
        validate_ir({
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
            "group_by": ["customers.customer_name"],
        })

        validate_ir({
            "ir_version": "1.2",
            "kind": "structured",
            "source": "customers",
            "joins": [{
                "left": "customers",
                "right": "orders",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "left",
            }],
            "operation": "lookup",
            "dimensions": ["customers.customer_name", "orders.order_id"],
        })

    def test_non_finite_relationship_confidence_rejected(self):
        with pytest.raises(IRValidationError):
            validate_ir({
                "ir_version": "1.2",
                "kind": "structured",
                "source": "orders",
                "joins": [{
                    "left": "orders",
                    "right": "customers",
                    "left_column": "customer_id",
                    "right_column": "customer_id",
                    "join_type": "inner",
                    "relationship_confidence": float("nan"),
                }],
                "operation": "preview",
            })

    def test_raw_sql_and_needs_clarification_still_rejected(self):
        with pytest.raises(IRValidationError, match="kind='structured'"):
            validate_ir({
                "ir_version": "1.2",
                "kind": "raw_sql",
                "sql": "SELECT * FROM orders JOIN customers ON orders.customer_id = customers.customer_id",
                "source_tables": ["orders", "customers"],
                "justification": "test",
            })
        with pytest.raises(IRValidationError, match="kind='structured'"):
            validate_ir({
                "ir_version": "1.2",
                "kind": "needs_clarification",
                "reason": "low_confidence",
                "options": [
                    {"label": "A", "resolves_to": {}},
                    {"label": "B", "resolves_to": {}},
                ],
            })


# =========================================================================
# P2.3.2 — DuckDB join compiler & multi-table execution
# =========================================================================

class TestP232DuckDBJoinCompilerAndExecution:
    """P2.3.2: INNER/LEFT join SQL compilation and exact handwritten-SQL parity."""

    def test_compile_inner_join_with_qualified_columns(self):
        sql = compile_ir({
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
            "metrics": [{"column": "orders.amount", "aggregation": "SUM", "alias": "total_spend"}],
            "group_by": ["customers.customer_name"],
            "order_by": [{"column": "total_spend", "direction": "DESC"}],
        })
        assert 'FROM "orders"' in sql
        assert 'INNER JOIN "customers" ON "orders"."customer_id" = "customers"."customer_id"' in sql
        assert 'SUM("orders"."amount") AS "total_spend"' in sql
        assert 'GROUP BY "customers"."customer_name"' in sql
        assert 'ORDER BY "total_spend" DESC' in sql
        validate_sql_safety(sql)

    def test_compile_left_join_sql(self):
        sql = compile_ir({
            "ir_version": "1.2",
            "kind": "structured",
            "source": "customers",
            "joins": [{
                "left": "customers",
                "right": "orders",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "left",
            }],
            "operation": "lookup",
            "dimensions": ["customers.customer_name", "orders.order_id"],
        })
        assert 'FROM "customers"' in sql
        assert 'LEFT JOIN "orders" ON "customers"."customer_id" = "orders"."customer_id"' in sql
        validate_sql_safety(sql)

    def test_safe_identifier_quoting_with_spaces_quotes_and_dots(self):
        ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": 'sales "2026"',
            "joins": [{
                "left": 'sales "2026"',
                "right": "cust-info",
                "left_column": "cust id",
                "right_column": 'id"key',
                "join_type": "inner",
            }],
            "operation": "lookup",
            "dimensions": ['sales "2026".v1.2', "cust-info.full name"],
        }
        sql = compile_ir(ir)
        assert 'FROM "sales ""2026"""' in sql
        assert (
            'INNER JOIN "cust-info" ON "sales ""2026"""."cust id" = "cust-info"."id""key"'
            in sql
        )
        assert '"sales ""2026"""."v1.2"' in sql
        assert '"cust-info"."full name"' in sql
        validate_sql_safety(sql)

    def test_two_table_inner_join_matches_handwritten_sql(self):
        ir = {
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
            "metrics": [{"column": "orders.amount", "aggregation": "SUM", "alias": "total_amount"}],
            "group_by": ["customers.customer_name"],
            "order_by": [{"column": "total_amount", "direction": "DESC"}],
        }
        compiled_sql = compile_ir(ir)
        actual = execute_multi_table_query(
            compiled_sql,
            {
                "orders": TableSource(ORDERS_CSV),
                "customers": TableSource(CUSTOMERS_CSV),
            },
        )

        handwritten_sql = """
            SELECT SUM("orders"."amount") AS "total_amount", "customers"."customer_name"
            FROM "orders"
            INNER JOIN "customers" ON "orders"."customer_id" = "customers"."customer_id"
            GROUP BY "customers"."customer_name"
            ORDER BY "total_amount" DESC
        """
        expected = _handwritten_duckdb_result(
            handwritten_sql,
            {
                "orders": pd.read_csv(io.BytesIO(ORDERS_CSV)),
                "customers": pd.read_csv(io.BytesIO(CUSTOMERS_CSV)),
            },
        )

        assert actual == expected
        # ORD-5 (C99) is excluded by INNER JOIN; Charlie=200, Alice=175, Bob=50
        assert actual["rows"] == [[200.0, "Charlie"], [175.0, "Alice"], [50.0, "Bob"]]

    def test_two_table_left_join_preserves_unmatched_rows_and_matches_handwritten_sql(self):
        ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "customers",
            "joins": [{
                "left": "customers",
                "right": "orders",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "left",
                "relationship_confidence": 0.95,
            }],
            "operation": "aggregation",
            "metrics": [{"column": "orders.order_id", "aggregation": "COUNT", "alias": "order_count"}],
            "group_by": ["customers.customer_name"],
            "order_by": [{"column": "customers.customer_name", "direction": "ASC"}],
        }
        compiled_sql = compile_ir(ir)
        actual = execute_multi_table_query(
            compiled_sql,
            {
                "customers": TableSource(CUSTOMERS_CSV),
                "orders": TableSource(ORDERS_CSV),
            },
        )

        handwritten_sql = """
            SELECT COUNT("orders"."order_id") AS "order_count", "customers"."customer_name"
            FROM "customers"
            LEFT JOIN "orders" ON "customers"."customer_id" = "orders"."customer_id"
            GROUP BY "customers"."customer_name"
            ORDER BY "customers"."customer_name" ASC
        """
        expected = _handwritten_duckdb_result(
            handwritten_sql,
            {
                "customers": pd.read_csv(io.BytesIO(CUSTOMERS_CSV)),
                "orders": pd.read_csv(io.BytesIO(ORDERS_CSV)),
            },
        )

        assert actual == expected
        # Diana has 0 orders and MUST be preserved by LEFT JOIN
        assert actual["rows"] == [[2, "Alice"], [1, "Bob"], [1, "Charlie"], [0, "Diana"]]

    def test_three_table_chained_join_with_filter_matches_handwritten_sql(self):
        ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "orders",
            "joins": [
                {
                    "left": "orders",
                    "right": "customers",
                    "left_column": "customer_id",
                    "right_column": "customer_id",
                    "join_type": "inner",
                },
                {
                    "left": "orders",
                    "right": "products",
                    "left_column": "product_id",
                    "right_column": "product_id",
                    "join_type": "inner",
                },
            ],
            "operation": "filter",
            "dimensions": [
                "orders.order_id",
                "customers.customer_name",
                "products.product_name",
                "orders.amount",
            ],
            "filters": [{"column": "products.category", "operator": "=", "value": "Hardware"}],
            "order_by": [{"column": "orders.order_id", "direction": "ASC"}],
        }
        compiled_sql = compile_ir(ir)
        actual = execute_multi_table_query(
            compiled_sql,
            {
                "orders": TableSource(ORDERS_CSV),
                "customers": TableSource(CUSTOMERS_CSV),
                "products": TableSource(PRODUCTS_CSV),
            },
        )

        handwritten_sql = """
            SELECT "orders"."order_id", "customers"."customer_name",
                   "products"."product_name", "orders"."amount"
            FROM "orders"
            INNER JOIN "customers" ON "orders"."customer_id" = "customers"."customer_id"
            INNER JOIN "products" ON "orders"."product_id" = "products"."product_id"
            WHERE "products"."category" = 'Hardware'
            ORDER BY "orders"."order_id" ASC
        """
        expected = _handwritten_duckdb_result(
            handwritten_sql,
            {
                "orders": pd.read_csv(io.BytesIO(ORDERS_CSV)),
                "customers": pd.read_csv(io.BytesIO(CUSTOMERS_CSV)),
                "products": pd.read_csv(io.BytesIO(PRODUCTS_CSV)),
            },
        )

        assert actual == expected
        assert actual["rows"] == [
            ["ORD-1", "Alice", "Laptop", 100.0],
            ["ORD-4", "Charlie", "Laptop", 200.0],
        ]

    def test_multisheet_excel_join_executes_with_exact_source_sheets(self):
        ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "wb_customers",
            "joins": [{
                "left": "wb_customers",
                "right": "wb_orders",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "left",
                "relationship_confidence": 0.95,
            }],
            "operation": "aggregation",
            "metrics": [{"column": "wb_orders.amount", "aggregation": "SUM", "alias": "spend"}],
            "group_by": ["wb_customers.customer_name"],
            "order_by": [{"column": "wb_customers.customer_name", "direction": "ASC"}],
        }
        sql = compile_ir(ir)
        result = execute_multi_table_query(
            sql,
            {
                "wb_customers": TableSource(MULTITABLE_XLSX, source_sheet="Customers"),
                "wb_orders": TableSource(MULTITABLE_XLSX, source_sheet="Orders"),
            },
        )
        assert result["columns"] == ["spend", "customer_name"]
        assert result["rows"] == [[175.0, "Alice"], [50.0, "Bob"], [None, "Charlie"]]

    def test_compile_ir_rejects_low_relationship_confidence_unless_confirmed(self):
        ir_low = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "orders",
            "joins": [{
                "left": "orders",
                "right": "customers",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "inner",
                "relationship_confidence": 0.35,
            }],
            "operation": "preview",
        }
        with pytest.raises(JoinCompilationError, match="relationship_confidence"):
            compile_ir(ir_low)

        # Unconfirmed low-confidence known relationship rejected even if IR omits confidence
        ir_no_conf = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "orders",
            "joins": [{
                "left": "orders",
                "right": "customers",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "inner",
            }],
            "operation": "preview",
        }
        with pytest.raises(JoinCompilationError, match="low-confidence"):
            compile_ir(
                ir_no_conf,
                known_relationships=[{
                    "source_table": "orders",
                    "source_column": "customer_id",
                    "target_table": "customers",
                    "target_column": "customer_id",
                    "confidence": 0.30,
                    "confirmed": False,
                }],
            )

        # Confirmed relationship is permitted even if heuristic confidence was low
        sql_ok = compile_ir(
            ir_no_conf,
            known_relationships=[{
                "source_table": "orders",
                "source_column": "customer_id",
                "target_table": "customers",
                "target_column": "customer_id",
                "confidence": 0.30,
                "confirmed": True,
            }],
        )
        assert 'INNER JOIN "customers"' in sql_ok

    def test_multi_table_execution_enforces_row_cap_and_sql_safety(self):
        with pytest.raises(ComplexityCapError, match="exceeds the maximum"):
            execute_multi_table_query(
                'SELECT * FROM "orders" INNER JOIN "customers" '
                'ON "orders"."customer_id" = "customers"."customer_id"',
                {
                    "orders": TableSource(ORDERS_CSV),        # 5 rows
                    "customers": TableSource(CUSTOMERS_CSV),  # 4 rows -> total 9 > 8
                },
                max_rows=8,
            )

        with pytest.raises(SQLSafetyError):
            execute_multi_table_query(
                'DROP TABLE "orders"',
                {"orders": TableSource(ORDERS_CSV)},
            )

    def test_single_table_execution_preserved(self):
        """Single-table IR still compiles to FROM \"data\" and executes identically."""
        sql = compile_ir({
            "ir_version": "1.2",
            "kind": "structured",
            "source": "orders",
            "operation": "aggregation",
            "metrics": [{"column": "orders.amount", "aggregation": "SUM", "alias": "total"}],
        })
        assert 'FROM "data"' in sql
        assert 'SUM("amount") AS "total"' in sql
        res = execute_query(sql, ORDERS_CSV)
        assert res == {"columns": ["total"], "rows": [[450.0]]}


# =========================================================================
# P2.3.3 — Join security & workspace isolation
# =========================================================================

class TestP233JoinSecurityValidator:
    """P2.3.3: strict workspace isolation and catalog validation on joins."""

    @staticmethod
    def _sample_catalog(ws_a: str, ws_b: str) -> list[dict[str, Any]]:
        return [
            {
                "id": str(uuid4()),
                "workspace_id": ws_a,
                "name": "orders",
                "columns": [
                    {"name": "order_id", "data_type": "text", "workspace_id": ws_a},
                    {"name": "customer_id", "data_type": "text", "workspace_id": ws_a},
                    {"name": "amount", "data_type": "decimal", "workspace_id": ws_a},
                    {"name": "region", "data_type": "text", "workspace_id": ws_a},
                ],
            },
            {
                "id": str(uuid4()),
                "workspace_id": ws_a,
                "name": "customers",
                "columns": [
                    {"name": "customer_id", "data_type": "text", "workspace_id": ws_a},
                    {"name": "customer_name", "data_type": "text", "workspace_id": ws_a},
                    {"name": "region", "data_type": "text", "workspace_id": ws_a},
                ],
            },
            {
                "id": str(uuid4()),
                "workspace_id": ws_b,
                "name": "secret_customers_b",
                "columns": [
                    {"name": "customer_id", "data_type": "text", "workspace_id": ws_b},
                    {"name": "ssn", "data_type": "text", "workspace_id": ws_b},
                ],
            },
        ]

    def test_valid_same_workspace_join_passes(self):
        ws_a, ws_b = str(uuid4()), str(uuid4())
        catalog = self._sample_catalog(ws_a, ws_b)
        ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "orders",
            "joins": [{
                "left": "orders",
                "right": "customers",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "inner",
            }],
            "operation": "aggregation",
            "metrics": [{"column": "orders.amount", "aggregation": "SUM", "alias": "total"}],
            "group_by": ["customers.customer_name"],
            "order_by": [{"column": "total", "direction": "DESC"}],
        }
        tables = validate_join_safety(ir, workspace_id=ws_a, authorized_tables=catalog)
        assert tables == ["orders", "customers"]

    def test_adversarial_cross_workspace_join_rejected(self):
        """Adversarial fixture: Workspace A table joined to Workspace B table MUST fail."""
        ws_a, ws_b = str(uuid4()), str(uuid4())
        catalog = self._sample_catalog(ws_a, ws_b)

        ir_cross = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "orders",
            "joins": [{
                "left": "orders",
                "right": "secret_customers_b",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "inner",
            }],
            "operation": "lookup",
            "dimensions": ["orders.order_id", "secret_customers_b.ssn"],
        }

        with pytest.raises(JoinSafetyError) as exc_info:
            validate_join_safety(ir_cross, workspace_id=ws_a, authorized_tables=catalog)
        assert exc_info.value.reason_code == "cross_workspace_table"
        assert ws_b not in str(exc_info.value)

        # Even if Workspace B's table is NOT in the passed catalog, still rejected
        ws_a_only_catalog = [t for t in catalog if t["workspace_id"] == ws_a]
        with pytest.raises(JoinSafetyError) as exc_info2:
            validate_join_safety(ir_cross, workspace_id=ws_a, authorized_tables=ws_a_only_catalog)
        assert exc_info2.value.reason_code == "unauthorized_table"

    def test_cross_workspace_source_and_indirect_column_qualifier_rejected(self):
        ws_a, ws_b = str(uuid4()), str(uuid4())
        catalog = self._sample_catalog(ws_a, ws_b)

        # Cross-workspace source
        with pytest.raises(JoinSafetyError) as exc_src:
            validate_join_safety(
                {
                    "ir_version": "1.2",
                    "kind": "structured",
                    "source": "secret_customers_b",
                    "operation": "preview",
                },
                workspace_id=ws_a,
                authorized_tables=catalog,
            )
        assert exc_src.value.reason_code == "cross_workspace_table"

        # Indirect qualified column targeting workspace B table inside filter/dimensions
        with pytest.raises(JoinSafetyError) as exc_ind:
            validate_join_safety(
                {
                    "ir_version": "1.2",
                    "kind": "structured",
                    "source": "orders",
                    "operation": "filter",
                    "dimensions": ["orders.order_id", "secret_customers_b.ssn"],
                },
                workspace_id=ws_a,
                authorized_tables=catalog,
            )
        assert exc_ind.value.reason_code == "cross_workspace_table"

    def test_invalid_join_columns_and_incompatible_types_rejected(self):
        ws_a, ws_b = str(uuid4()), str(uuid4())
        catalog = self._sample_catalog(ws_a, ws_b)

        # Nonexistent join column
        with pytest.raises(JoinSafetyError) as exc_col:
            validate_join_safety(
                {
                    "ir_version": "1.2",
                    "kind": "structured",
                    "source": "orders",
                    "joins": [{
                        "left": "orders",
                        "right": "customers",
                        "left_column": "no_such_col",
                        "right_column": "customer_id",
                        "join_type": "inner",
                    }],
                    "operation": "preview",
                },
                workspace_id=ws_a,
                authorized_tables=catalog,
            )
        assert exc_col.value.reason_code == "invalid_column"

        # Incompatible join types: decimal (amount) vs text (customer_name)
        with pytest.raises(JoinSafetyError) as exc_type:
            validate_join_safety(
                {
                    "ir_version": "1.2",
                    "kind": "structured",
                    "source": "orders",
                    "joins": [{
                        "left": "orders",
                        "right": "customers",
                        "left_column": "amount",
                        "right_column": "customer_name",
                        "join_type": "inner",
                    }],
                    "operation": "preview",
                },
                workspace_id=ws_a,
                authorized_tables=catalog,
            )
        assert exc_type.value.reason_code == "incompatible_join_types"

    def test_ambiguous_unqualified_column_and_unknown_select_column_rejected(self):
        ws_a, ws_b = str(uuid4()), str(uuid4())
        catalog = self._sample_catalog(ws_a, ws_b)

        # Both orders and customers have 'region' -> unqualified 'region' is ambiguous
        with pytest.raises(JoinSafetyError) as exc_amb:
            validate_join_safety(
                {
                    "ir_version": "1.2",
                    "kind": "structured",
                    "source": "orders",
                    "joins": [{
                        "left": "orders",
                        "right": "customers",
                        "left_column": "customer_id",
                        "right_column": "customer_id",
                        "join_type": "inner",
                    }],
                    "operation": "lookup",
                    "dimensions": ["orders.order_id", "region"],
                },
                workspace_id=ws_a,
                authorized_tables=catalog,
            )
        assert exc_amb.value.reason_code == "ambiguous_column"

        # Nonexistent column in dimensions
        with pytest.raises(JoinSafetyError) as exc_missing:
            validate_join_safety(
                {
                    "ir_version": "1.2",
                    "kind": "structured",
                    "source": "orders",
                    "joins": [{
                        "left": "orders",
                        "right": "customers",
                        "left_column": "customer_id",
                        "right_column": "customer_id",
                        "join_type": "inner",
                    }],
                    "operation": "lookup",
                    "dimensions": ["customers.nonexistent"],
                },
                workspace_id=ws_a,
                authorized_tables=catalog,
            )
        assert exc_missing.value.reason_code == "invalid_column"


class TestP233EndToEndQueryEndpointSecurityAndExecution:
    """End-to-end POST /workspaces/{id}/query multi-table execution & isolation."""

    def _setup_workspace_fixtures(self):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        t_orders = str(uuid4())
        t_customers = str(uuid4())
        f_orders = str(uuid4())
        f_customers = str(uuid4())
        h_orders = hashlib.sha256(ORDERS_CSV).hexdigest()
        h_customers = hashlib.sha256(CUSTOMERS_CSV).hexdigest()

        orders_table = {
            "id": t_orders,
            "workspace_id": ws_a,
            "file_id": f_orders,
            "name": "orders",
            "source_sheet": None,
            "columns": [
                {"name": "order_id", "data_type": "text", "workspace_id": ws_a, "table_id": t_orders},
                {"name": "customer_id", "data_type": "text", "workspace_id": ws_a, "table_id": t_orders},
                {"name": "product_id", "data_type": "text", "workspace_id": ws_a, "table_id": t_orders},
                {"name": "amount", "data_type": "decimal", "workspace_id": ws_a, "table_id": t_orders},
                {"name": "region", "data_type": "text", "workspace_id": ws_a, "table_id": t_orders},
            ],
        }
        customers_table = {
            "id": t_customers,
            "workspace_id": ws_a,
            "file_id": f_customers,
            "name": "customers",
            "source_sheet": None,
            "columns": [
                {"name": "customer_id", "data_type": "text", "workspace_id": ws_a, "table_id": t_customers},
                {"name": "customer_name", "data_type": "text", "workspace_id": ws_a, "table_id": t_customers},
                {"name": "region", "data_type": "text", "workspace_id": ws_a, "table_id": t_customers},
                {"name": "tier", "data_type": "text", "workspace_id": ws_a, "table_id": t_customers},
            ],
        }
        files_by_id = {
            f_orders: {
                "id": f_orders,
                "workspace_id": ws_a,
                "filename": "orders.csv",
                "content_hash": h_orders,
                "storage_path": f"{ws_a}/{h_orders}/orders.csv",
                "state": "READY",
            },
            f_customers: {
                "id": f_customers,
                "workspace_id": ws_a,
                "filename": "customers.csv",
                "content_hash": h_customers,
                "storage_path": f"{ws_a}/{h_customers}/customers.csv",
                "state": "READY",
            },
        }
        relationships = [{
            "id": str(uuid4()),
            "workspace_id": ws_a,
            "source_table_id": t_orders,
            "source_column": "customer_id",
            "target_table_id": t_customers,
            "target_column": "customer_id",
            "confidence": 0.95,
            "detection_method": "value_overlap",
            "confirmed": False,
        }]
        return {
            "ws_a": ws_a,
            "ws_b": ws_b,
            "t_orders": t_orders,
            "t_customers": t_customers,
            "f_orders": f_orders,
            "f_customers": f_customers,
            "orders_table": orders_table,
            "customers_table": customers_table,
            "files_by_id": files_by_id,
            "relationships": relationships,
            "bytes_by_file_id": {f_orders: ORDERS_CSV, f_customers: CUSTOMERS_CSV},
        }

    def test_valid_multitable_csv_join_executes_end_to_end_via_sh1_boundary(self):
        fx = self._setup_workspace_fixtures()
        mock_rls = _make_table_aware_rls_mock(
            files_by_id=fx["files_by_id"],
            catalog_tables=[fx["orders_table"], fx["customers_table"]],
            catalog_columns=fx["orders_table"]["columns"] + fx["customers_table"]["columns"],
            relationships=fx["relationships"],
        )

        def _fake_fetch(**kwargs):
            return fx["bytes_by_file_id"][kwargs["file_id"]]

        with (
            patch("app.api.query.get_table_with_columns", return_value=fx["orders_table"]),
            patch("app.core.supabase_client.rls_client", return_value=mock_rls),
            patch("app.api.query.plan_query") as mock_plan,
            patch("app.api.query.fetch_file", side_effect=_fake_fetch) as mock_fetch,
        ):
            mock_plan.return_value = {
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
                "metrics": [{"column": "orders.amount", "aggregation": "SUM", "alias": "total_amount"}],
                "group_by": ["customers.customer_name"],
                "order_by": [{"column": "total_amount", "direction": "DESC"}],
                "confidence": 0.94,
            }
            client = _make_query_client()
            resp = client.post(
                f"/workspaces/{fx['ws_a']}/query",
                json={"question": "Total order amount by customer name", "table_id": fx["t_orders"]},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["columns"] == ["total_amount", "customer_name"]
        assert body["rows"] == [[200.0, "Charlie"], [175.0, "Alice"], [50.0, "Bob"]]
        assert 'INNER JOIN "customers"' in body["sql"]
        # Both authorized workspace files were fetched through the hardened boundary
        assert mock_fetch.call_count == 2
        fetched_fids = {c.kwargs["file_id"] for c in mock_fetch.call_args_list}
        assert fetched_fids == {fx["f_orders"], fx["f_customers"]}
        # Planner received related_tables and resolved relationships
        plan_kwargs = mock_plan.call_args.kwargs
        assert len(plan_kwargs["related_tables"]) == 1
        assert plan_kwargs["related_tables"][0]["name"] == "customers"
        assert len(plan_kwargs["relationships"]) == 1
        assert plan_kwargs["relationships"][0]["source_table"] == "orders"
        assert plan_kwargs["relationships"][0]["target_table"] == "customers"

    def test_multisheet_excel_join_deduplicates_storage_fetch(self):
        ws_a = str(uuid4())
        f_wb = str(uuid4())
        t_orders = str(uuid4())
        t_customers = str(uuid4())
        h_wb = hashlib.sha256(MULTITABLE_XLSX).hexdigest()

        orders_tbl = {
            "id": t_orders,
            "workspace_id": ws_a,
            "file_id": f_wb,
            "name": "wb_orders",
            "source_sheet": "Orders",
            "columns": [
                {"name": "order_id", "data_type": "text", "workspace_id": ws_a, "table_id": t_orders},
                {"name": "customer_id", "data_type": "text", "workspace_id": ws_a, "table_id": t_orders},
                {"name": "amount", "data_type": "decimal", "workspace_id": ws_a, "table_id": t_orders},
            ],
        }
        customers_tbl = {
            "id": t_customers,
            "workspace_id": ws_a,
            "file_id": f_wb,
            "name": "wb_customers",
            "source_sheet": "Customers",
            "columns": [
                {"name": "customer_id", "data_type": "text", "workspace_id": ws_a, "table_id": t_customers},
                {"name": "customer_name", "data_type": "text", "workspace_id": ws_a, "table_id": t_customers},
                {"name": "segment", "data_type": "text", "workspace_id": ws_a, "table_id": t_customers},
            ],
        }
        mock_rls = _make_table_aware_rls_mock(
            files_by_id={
                f_wb: {
                    "id": f_wb,
                    "workspace_id": ws_a,
                    "filename": "company.xlsx",
                    "content_hash": h_wb,
                    "storage_path": f"{ws_a}/{h_wb}/company.xlsx",
                    "state": "READY",
                }
            },
            catalog_tables=[orders_tbl, customers_tbl],
            catalog_columns=orders_tbl["columns"] + customers_tbl["columns"],
            relationships=[{
                "id": str(uuid4()),
                "workspace_id": ws_a,
                "source_table_id": t_orders,
                "source_column": "customer_id",
                "target_table_id": t_customers,
                "target_column": "customer_id",
                "confidence": 0.95,
                "detection_method": "value_overlap",
                "confirmed": False,
            }],
        )

        with (
            patch("app.api.query.get_table_with_columns", return_value=customers_tbl),
            patch("app.core.supabase_client.rls_client", return_value=mock_rls),
            patch("app.api.query.plan_query") as mock_plan,
            patch("app.api.query.fetch_file", return_value=MULTITABLE_XLSX) as mock_fetch,
        ):
            mock_plan.return_value = {
                "ir_version": "1.2",
                "kind": "structured",
                "source": "wb_customers",
                "joins": [{
                    "left": "wb_customers",
                    "right": "wb_orders",
                    "left_column": "customer_id",
                    "right_column": "customer_id",
                    "join_type": "left",
                    "relationship_confidence": 0.95,
                }],
                "operation": "aggregation",
                "metrics": [{"column": "wb_orders.amount", "aggregation": "SUM", "alias": "spend"}],
                "group_by": ["wb_customers.customer_name"],
                "order_by": [{"column": "wb_customers.customer_name", "direction": "ASC"}],
                "confidence": 0.92,
            }
            client = _make_query_client()
            resp = client.post(
                f"/workspaces/{ws_a}/query",
                json={"question": "Show all customers and total spend", "table_id": t_customers},
            )

        assert resp.status_code == 200
        assert resp.json()["rows"] == [[175.0, "Alice"], [50.0, "Bob"], [None, "Charlie"]]
        # Shared workbook is downloaded only once
        mock_fetch.assert_called_once()

    def test_cross_workspace_join_rejected_403_before_storage_or_execution(self, caplog):
        """Adversarial HTTP test: planner emits cross-workspace join -> 403 before fetch_file."""
        fx = self._setup_workspace_fixtures()
        mock_rls = _make_table_aware_rls_mock(
            files_by_id=fx["files_by_id"],
            catalog_tables=[fx["orders_table"], fx["customers_table"]],
            catalog_columns=fx["orders_table"]["columns"] + fx["customers_table"]["columns"],
            relationships=fx["relationships"],
        )

        with (
            patch("app.api.query.get_table_with_columns", return_value=fx["orders_table"]),
            patch("app.core.supabase_client.rls_client", return_value=mock_rls),
            patch("app.api.query.plan_query") as mock_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
            patch("app.api.query.execute_multi_table_query") as spy_exec,
            caplog.at_level(logging.DEBUG),
        ):
            mock_plan.return_value = {
                "ir_version": "1.2",
                "kind": "structured",
                "source": "orders",
                "joins": [{
                    "left": "orders",
                    "right": "workspace_b_secret_payroll",
                    "left_column": "customer_id",
                    "right_column": "customer_id",
                    "join_type": "inner",
                }],
                "operation": "lookup",
                "dimensions": ["orders.order_id", "workspace_b_secret_payroll.salary"],
                "confidence": 0.99,
            }
            client = _make_query_client()
            resp = client.post(
                f"/workspaces/{fx['ws_a']}/query",
                json={"question": "Show orders with salaries", "table_id": fx["t_orders"]},
            )

        assert resp.status_code == 403
        spy_fetch.assert_not_called()
        spy_exec.assert_not_called()
        assert "workspace_b_secret_payroll" not in resp.text

    def test_joined_file_tampered_storage_path_blocked_before_any_fetch(self, caplog):
        """If a joined table's file has a cross-workspace storage_path, abort BEFORE fetching ANY file."""
        fx = self._setup_workspace_fixtures()
        fx["files_by_id"][fx["f_customers"]]["storage_path"] = (
            f"{fx['ws_b']}/{fx['files_by_id'][fx['f_customers']]['content_hash']}/SECRET_B.csv"
        )
        mock_rls = _make_table_aware_rls_mock(
            files_by_id=fx["files_by_id"],
            catalog_tables=[fx["orders_table"], fx["customers_table"]],
            catalog_columns=fx["orders_table"]["columns"] + fx["customers_table"]["columns"],
            relationships=fx["relationships"],
        )

        with (
            patch("app.api.query.get_table_with_columns", return_value=fx["orders_table"]),
            patch("app.core.supabase_client.rls_client", return_value=mock_rls),
            patch("app.api.query.plan_query") as mock_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
            caplog.at_level(logging.DEBUG),
        ):
            mock_plan.return_value = {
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
                "operation": "lookup",
                "dimensions": ["orders.order_id", "customers.customer_name"],
                "confidence": 0.95,
            }
            client = _make_query_client()
            resp = client.post(
                f"/workspaces/{fx['ws_a']}/query",
                json={"question": "Show orders with customer names", "table_id": fx["t_orders"]},
            )

        assert resp.status_code == 500
        spy_fetch.assert_not_called()
        assert "SECRET_B" not in resp.text
        assert fx["ws_b"] not in resp.text
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "SECRET_B" not in logged
        assert fx["ws_b"] not in logged

    def test_joined_file_not_ready_returns_409_before_any_fetch(self):
        fx = self._setup_workspace_fixtures()
        fx["files_by_id"][fx["f_customers"]]["state"] = "PROCESSING"
        mock_rls = _make_table_aware_rls_mock(
            files_by_id=fx["files_by_id"],
            catalog_tables=[fx["orders_table"], fx["customers_table"]],
            catalog_columns=fx["orders_table"]["columns"] + fx["customers_table"]["columns"],
            relationships=fx["relationships"],
        )

        with (
            patch("app.api.query.get_table_with_columns", return_value=fx["orders_table"]),
            patch("app.core.supabase_client.rls_client", return_value=mock_rls),
            patch("app.api.query.plan_query") as mock_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
        ):
            mock_plan.return_value = {
                "ir_version": "1.2",
                "kind": "structured",
                "source": "orders",
                "joins": [{
                    "left": "orders",
                    "right": "customers",
                    "left_column": "customer_id",
                    "right_column": "customer_id",
                    "join_type": "inner",
                }],
                "operation": "lookup",
                "dimensions": ["orders.order_id", "customers.customer_name"],
                "confidence": 0.95,
            }
            client = _make_query_client()
            resp = client.post(
                f"/workspaces/{fx['ws_a']}/query",
                json={"question": "Show orders with customer names", "table_id": fx["t_orders"]},
            )

        assert resp.status_code == 409
        spy_fetch.assert_not_called()

    def test_ambiguous_or_low_confidence_join_returns_fallback_before_storage_fetch(self):
        fx = self._setup_workspace_fixtures()
        fx["relationships"][0]["confidence"] = 0.30
        fx["relationships"][0]["confirmed"] = False
        mock_rls = _make_table_aware_rls_mock(
            files_by_id=fx["files_by_id"],
            catalog_tables=[fx["orders_table"], fx["customers_table"]],
            catalog_columns=fx["orders_table"]["columns"] + fx["customers_table"]["columns"],
            relationships=fx["relationships"],
        )

        with (
            patch("app.api.query.get_table_with_columns", return_value=fx["orders_table"]),
            patch("app.core.supabase_client.rls_client", return_value=mock_rls),
            patch("app.api.query.plan_query") as mock_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
            patch("app.api.query.execute_multi_table_query") as spy_exec,
        ):
            mock_plan.return_value = {
                "ir_version": "1.2",
                "kind": "structured",
                "source": "orders",
                "joins": [{
                    "left": "orders",
                    "right": "customers",
                    "left_column": "customer_id",
                    "right_column": "customer_id",
                    "join_type": "inner",
                    "relationship_confidence": 0.30,
                }],
                "operation": "lookup",
                "dimensions": ["orders.order_id", "customers.customer_name"],
                "confidence": 0.90,
            }
            client = _make_query_client()
            resp = client.post(
                f"/workspaces/{fx['ws_a']}/query",
                json={"question": "Show orders with customer names", "table_id": fx["t_orders"]},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["fallback"] is True
        assert body["message"] == JOIN_CONFIDENCE_FALLBACK_MESSAGE
        spy_fetch.assert_not_called()
        spy_exec.assert_not_called()

    def test_write_intent_on_multitable_question_blocked_before_db_llm_or_storage(self):
        ws_a = str(uuid4())
        with (
            patch("app.api.query.get_table_with_columns") as spy_table,
            patch("app.api.query.plan_query") as spy_plan,
            patch("app.api.query.fetch_file") as spy_fetch,
        ):
            client = _make_query_client()
            resp = client.post(
                f"/workspaces/{ws_a}/query",
                json={
                    "question": "delete all orders joined with customers in West",
                    "table_id": str(uuid4()),
                },
            )
        assert resp.status_code == 400
        assert "read-only" in resp.json()["detail"].lower()
        spy_table.assert_not_called()
        spy_plan.assert_not_called()
        spy_fetch.assert_not_called()

    def test_repair_cannot_smuggle_cross_workspace_table(self):
        ws_a, ws_b = str(uuid4()), str(uuid4())
        authorized_tables = [
            {
                "id": str(uuid4()),
                "workspace_id": ws_a,
                "name": "orders",
                "columns": [
                    {"name": "order_id", "data_type": "text"},
                    {"name": "customer_id", "data_type": "text"},
                ],
            },
            {
                "id": str(uuid4()),
                "workspace_id": ws_b,
                "name": "secret_b",
                "columns": [
                    {"name": "customer_id", "data_type": "text"},
                    {"name": "secret", "data_type": "text"},
                ],
            },
        ]

        with patch("app.llm.repair.GroqAdapter") as mock_adapter_cls:
            mock_adapter = MagicMock()
            mock_adapter_cls.return_value = mock_adapter
            mock_adapter.generate.return_value = {
                "ir_version": "1.2",
                "kind": "structured",
                "source": "orders",
                "joins": [{
                    "left": "orders",
                    "right": "secret_b",
                    "left_column": "customer_id",
                    "right_column": "customer_id",
                    "join_type": "inner",
                }],
                "operation": "lookup",
                "dimensions": ["orders.order_id", "secret_b.secret"],
                "confidence": 0.95,
            }

            with pytest.raises(QueryRepairFailed) as exc_info:
                attempt_repair(
                    user_id="user-1",
                    original_ir={"ir_version": "1.2", "kind": "structured", "source": "orders", "operation": "preview"},
                    original_sql='SELECT * FROM "orders"',
                    error_message="some sql error",
                    columns_description="orders(order_id, customer_id)",
                    workspace_id=ws_a,
                    authorized_tables=authorized_tables,
                    table_sources={"orders": TableSource(ORDERS_CSV)},
                )
            assert "workspace/join safety" in exc_info.value.repair_error


# =========================================================================
# P2.3.4 — Multi-table planner, relationship confidence & ambiguity
# =========================================================================

class TestP234MultiTablePlannerAndAmbiguity:
    """P2.3.4: planner context, single LLM call, BYOK, confidence & ambiguous relationships."""

    def test_planner_passes_workspace_tables_and_relationships_in_single_llm_call(self):
        related_tables = [
            {
                "name": "customers",
                "columns": [
                    {"name": "customer_id", "data_type": "text"},
                    {"name": "customer_name", "data_type": "text"},
                ],
            }
        ]
        relationships = [
            {
                "source_table": "orders",
                "source_column": "customer_id",
                "target_table": "customers",
                "target_column": "customer_id",
                "confidence": 0.95,
                "detection_method": "value_overlap",
                "confirmed": False,
            }
        ]

        expected_ir = {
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
            "operation": "lookup",
            "dimensions": ["orders.order_id", "customers.customer_name"],
            "confidence": 0.92,
        }

        with patch("app.llm.planner.GroqAdapter") as mock_adapter_cls:
            mock_adapter = MagicMock()
            mock_adapter_cls.return_value = mock_adapter
            mock_adapter.generate.return_value = expected_ir

            ir = plan_query(
                user_id="byok-user-42",
                question="Show orders with customer names",
                table_name="orders",
                columns_description="order_id (text), customer_id (text), amount (decimal)",
                related_tables=related_tables,
                relationships=relationships,
            )

        assert ir == expected_ir
        # Exactly one LLM call (no unnecessary LLM calls) with BYOK user_id
        mock_adapter.generate.assert_called_once()
        kwargs = mock_adapter.generate.call_args.kwargs
        assert kwargs["user_id"] == "byok-user-42"
        assert kwargs["purpose"] == "query_planning"
        user_msg = kwargs["messages"][1]["content"]
        assert "customers" in user_msg
        assert "orders.customer_id <-> customers.customer_id" in user_msg
        assert "0.95" in user_msg
        # Returned IR validates cleanly against query-ir.schema.json
        validate_ir({k: v for k, v in ir.items() if k != "confidence"})

    def test_single_table_question_in_multitable_workspace_does_not_force_join(self):
        related_tables = [
            {"name": "customers", "columns": [{"name": "customer_id", "data_type": "text"}]}
        ]
        relationships = [{
            "source_table": "orders",
            "source_column": "customer_id",
            "target_table": "customers",
            "target_column": "customer_id",
            "confidence": 0.95,
            "detection_method": "name_similarity",
            "confirmed": False,
        }]
        single_table_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "orders",
            "operation": "aggregation",
            "metrics": [{"column": "amount", "aggregation": "SUM", "alias": "total_amount"}],
            "confidence": 0.96,
        }

        with patch("app.llm.planner.GroqAdapter") as mock_adapter_cls:
            mock_adapter = MagicMock()
            mock_adapter_cls.return_value = mock_adapter
            mock_adapter.generate.return_value = single_table_ir

            ir = plan_query(
                user_id="byok-user-42",
                question="What is the total order amount?",
                table_name="orders",
                columns_description="order_id (text), customer_id (text), amount (decimal)",
                related_tables=related_tables,
                relationships=relationships,
            )

        assert "joins" not in ir
        system_msg = mock_adapter.generate.call_args.kwargs["messages"][0]["content"]
        assert "DO NOT include \"joins\"" in system_msg

    def test_ambiguous_relationships_annotated_and_low_confidence_triggers_fallback(self):
        related_tables = [
            {
                "name": "customers",
                "columns": [
                    {"name": "id", "data_type": "text"},
                    {"name": "customer_name", "data_type": "text"},
                ],
            }
        ]
        ambiguous_rels = [
            {
                "source_table": "orders",
                "source_column": "billing_customer_id",
                "target_table": "customers",
                "target_column": "id",
                "confidence": 0.85,
                "detection_method": "name_similarity",
                "confirmed": False,
            },
            {
                "source_table": "orders",
                "source_column": "shipping_customer_id",
                "target_table": "customers",
                "target_column": "id",
                "confidence": 0.85,
                "detection_method": "name_similarity",
                "confirmed": False,
            },
        ]

        _tables_desc, rels_desc = format_multi_table_context(
            "orders", related_tables, ambiguous_rels
        )
        assert "AMBIGUOUS PAIR" in rels_desc
        assert "Multiple relationships exist between 'customers' and 'orders'" in rels_desc
        assert "confidence below 0.5" in rels_desc

        # When planner sets confidence < 0.5 due to ambiguity, check_confidence returns fallback
        low_conf_ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "orders",
            "joins": [{
                "left": "orders",
                "right": "customers",
                "left_column": "billing_customer_id",
                "right_column": "id",
                "join_type": "inner",
                "relationship_confidence": 0.85,
            }],
            "operation": "lookup",
            "dimensions": ["orders.order_id", "customers.customer_name"],
            "confidence": 0.35,
        }
        fb = check_confidence(low_conf_ir, relationships=ambiguous_rels)
        assert fb is not None
        assert fb["fallback"] is True
        assert fb["message"] == FALLBACK_MESSAGE

    def test_low_confidence_unconfirmed_relationship_triggers_fallback_even_with_high_planner_confidence(self):
        low_rel = [{
            "source_table": "orders",
            "source_column": "customer_id",
            "target_table": "customers",
            "target_column": "customer_id",
            "confidence": 0.32,
            "detection_method": "value_overlap",
            "confirmed": False,
        }]
        _t, rels_desc = format_multi_table_context(
            "orders",
            [{"name": "customers", "columns": [{"name": "customer_id", "data_type": "text"}]}],
            low_rel,
        )
        assert "LOW CONFIDENCE" in rels_desc

        # Even if planner returns confidence=0.9, check_confidence blocks unconfirmed low-confidence join
        ir = {
            "ir_version": "1.2",
            "kind": "structured",
            "source": "orders",
            "joins": [{
                "left": "orders",
                "right": "customers",
                "left_column": "customer_id",
                "right_column": "customer_id",
                "join_type": "inner",
                "relationship_confidence": 0.32,
            }],
            "operation": "lookup",
            "dimensions": ["orders.order_id", "customers.customer_name"],
            "confidence": 0.90,
        }
        fb = check_confidence(ir, relationships=low_rel)
        assert fb is not None
        assert fb["fallback"] is True
        assert fb["message"] == JOIN_CONFIDENCE_FALLBACK_MESSAGE
        assert fb["confidence"] == pytest.approx(0.32)

        # Confirmed relationship is permitted
        confirmed_rel = [{**low_rel[0], "confirmed": True}]
        assert check_confidence(ir, relationships=confirmed_rel) is None
