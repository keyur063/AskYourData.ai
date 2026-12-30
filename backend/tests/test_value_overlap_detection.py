"""
Automated tests for P2.2.2 — Value-overlap confirmation & refutation (Option B).

Note on test isolation:
  Database and Storage interactions in this file use the in-memory
  PostgREST/Storage mock (`FakeSupabaseStore`) behind `rls_client` and
  `fetch_file` (no live Supabase network calls). Live Supabase persistence,
  Storage access, and PostgreSQL RLS verification must be executed separately
  against a real database/project.

Coverage:
  1. Strict Option B scope: evaluates ONLY P2.2.1 candidates (including P2.2.1
     supported naming variations), with zero independent cross-name discovery.
  2. Reliable asymmetric overlap evaluation: complete target retention so
     relationships whose keys sit outside a naive target sample are confirmed;
     incomplete target profiles treated as inconclusive (never falsely refuted);
     empirical PK uniqueness asymmetry independent of canonical storage order.
  3. Precision-safe value normalization: 64-bit / >2**53 native integers without
     float conversion, safe integer-valued floats, unsafe float >=2**53 marked
     inconclusive, leading-zero / case-sensitive / whitespace-sensitive text
     identifiers, empty/whitespace-only/null exclusion, canonical UUID
     semantics, and DataFrame immutability.
  4. Exact rational scoring boundaries at 0.20, 0.50, and 0.80, MIN_CONFIDENCE
     filtering (0.65), and 0.990 boost capping.
  5. Repeated identical values, insufficient distinct evidence, and genuine
     low-cardinality lookup-table preservation with boost suppression.
  6. Missing files, parse failures, and resource-limit exhaustion treated as
     inconclusive without false refutation or deletion.
  7. Concurrency-safe DB mutation filters (`confirmed = False`, eligible
     `detection_method`), explicit refutation cleanup vs inconclusive
     preservation, `value_overlap` precedence over `name_similarity`, and
     idempotency.
  8. End-to-end CSV-to-CSV, Excel-to-Excel (same-workbook & cross-workbook
     with exact `source_sheet`), CSV-to-Excel, single-download-per-`file_id`,
     workspace isolation, unauthorized `storage_path` rejection, and zero raw
     dataset value leakage in logs.
"""
from __future__ import annotations

import io
import logging
import math
import os
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import duckdb
import numpy as np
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

from app.api.files import router as files_router
from app.catalog.relationship_detection import (
    ColumnMetadata,
    DETECTION_METHOD_NAME_SIMILARITY,
    DETECTION_METHOD_VALUE_OVERLAP,
    RelationshipCandidate,
    RelationshipDetectionError,
    TableMetadata,
    _load_candidate_table_dataframes,
    _parse_bounded_csv_columns,
    _preflight_excel_zip,
    _unordered_pair_key,
    detect_and_persist_relationships,
    detect_relationships,
    persist_relationships,
    refine_candidates_with_value_overlap,
)
from app.catalog.value_overlap import (
    EvaluationStatus,
    MAX_SAFE_FLOAT_INT,
    NormalizationMode,
    deterministic_stride_indices,
    evaluate_candidate_profiles,
    profile_series,
    select_normalization_mode,
)
from app.core.security import CurrentUser, require_user
from tests.test_relationship_detection import FakeSupabaseStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _tbl(
    name: str,
    columns: list[tuple[str, str]],
    *,
    workspace_id: str = "ws-1",
    table_id: str | None = None,
    source_sheet: str | None = None,
    file_id: str | None = None,
    row_count: int | None = None,
) -> TableMetadata:
    return TableMetadata(
        id=table_id or str(uuid4()),
        workspace_id=workspace_id,
        name=name,
        source_sheet=source_sheet,
        file_id=file_id,
        row_count=row_count,
        columns=tuple(ColumnMetadata(name=c, data_type=t) for c, t in columns),
    )


def _make_files_test_client(user_id: str | None = None, jwt: str = "user-jwt") -> TestClient:
    app = FastAPI()
    app.include_router(files_router)
    uid = user_id or str(uuid4())
    app.dependency_overrides[require_user] = lambda: CurrentUser(user_id=uid, jwt=jwt)
    return TestClient(app)


def _wire_upload_mocks(store: FakeSupabaseStore, ws_id: str, user_id: str):
    store.tables["workspaces"].append({"id": ws_id, "name": "Test WS", "created_by": user_id})

    def _fake_create_catalog_entry(
        workspace_id: str,
        file_id: str,
        table_name: str,
        row_count: int,
        columns: list[dict],
        source_sheet: str | None = None,
    ) -> dict:
        tid = str(uuid4())
        table_row = {
            "id": tid,
            "workspace_id": workspace_id,
            "file_id": file_id,
            "name": table_name,
            "row_count": row_count,
            "source_sheet": source_sheet,
        }
        store.tables["catalog_tables"].append(table_row)
        for col in columns:
            store.tables["catalog_columns"].append({
                "id": str(uuid4()),
                "workspace_id": workspace_id,
                "table_id": tid,
                "name": col["name"],
                "data_type": col["data_type"],
                "nullable": col["nullable"],
            })
        return table_row

    return _fake_create_catalog_entry


def _build_xlsx_bytes(sheets: list[tuple[str, list[list[Any]]]]) -> bytes:
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for sheet_name, rows in sheets:
        ws = wb.create_sheet(sheet_name)
        for r in rows:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# =========================================================================
# 1. Strict Option B Scope — P2.2.1 candidates only, zero cross-name discovery
# =========================================================================

class TestOptionBScope:

    def test_unrelated_column_names_with_identical_values_never_produce_candidates(self):
        orders = _tbl(
            "orders",
            [("order_id", "text"), ("client_ref", "text"), ("amount", "float")],
            table_id="t-orders",
        )
        customers = _tbl(
            "customers",
            [("customer_id", "text"), ("unit_price", "float")],
            table_id="t-customers",
        )
        dfs = {
            "t-orders": pd.DataFrame({
                "order_id": [f"ORD{i}" for i in range(10)],
                "client_ref": [f"CUST-{i:03d}" for i in range(10)],
                "amount": [19.99 * (i + 1) for i in range(10)],
            }),
            "t-customers": pd.DataFrame({
                "customer_id": [f"CUST-{i:03d}" for i in range(10)],
                "unit_price": [19.99 * (i + 1) for i in range(10)],
            }),
        }

        name_cands = detect_relationships([orders, customers])
        assert name_cands == []

        refined, refuted = refine_candidates_with_value_overlap(
            [orders, customers], name_cands, dfs
        )
        assert refined == []
        assert refuted == frozenset()

    def test_differently_named_columns_emitted_by_p221_are_evaluated_by_value_overlap(self):
        # P2.2.1 emits `orders.cust_id -> customers.id` (0.820) via abbreviation + bare PK.
        orders = _tbl("orders", [("order_id", "integer"), ("cust_id", "integer")], table_id="t-ord")
        customers = _tbl("customers", [("id", "integer"), ("name", "text")], table_id="t-cust")

        name_cands = detect_relationships([orders, customers])
        assert len(name_cands) == 1
        assert name_cands[0].confidence == 0.82
        assert name_cands[0].detection_method == DETECTION_METHOD_NAME_SIMILARITY

        # Case 1: High overlap -> boosted +0.05 (0.820 -> 0.870, value_overlap)
        dfs_match = {
            "t-ord": pd.DataFrame({
                "order_id": list(range(1, 13)),
                "cust_id": [101, 102, 103, 104, 105, 106] * 2,
            }),
            "t-cust": pd.DataFrame({
                "id": [101, 102, 103, 104, 105, 106, 107, 108],
                "name": [f"C{i}" for i in range(8)],
            }),
        }
        refined_ok, refuted_ok = refine_candidates_with_value_overlap(
            [orders, customers], name_cands, dfs_match
        )
        assert len(refined_ok) == 1
        assert refined_ok[0].confidence == 0.87
        assert refined_ok[0].detection_method == DETECTION_METHOD_VALUE_OVERLAP
        assert refuted_ok == frozenset()

        # Case 2: Disjoint values -> refuted & excluded
        dfs_disjoint = {
            "t-ord": pd.DataFrame({
                "order_id": list(range(1, 7)),
                "cust_id": [901, 902, 903, 904, 905, 906],
            }),
            "t-cust": pd.DataFrame({
                "id": [101, 102, 103, 104, 105, 106],
                "name": [f"C{i}" for i in range(6)],
            }),
        }
        refined_bad, refuted_bad = refine_candidates_with_value_overlap(
            [orders, customers], name_cands, dfs_disjoint
        )
        assert refined_bad == []
        assert len(refuted_bad) == 1


# =========================================================================
# 2. Reliable Asymmetric Overlap Evaluation & Sampling Guarantees
# =========================================================================

class TestReliableOverlapAndAsymmetricSampling:

    def test_large_target_table_retains_complete_domain_where_naive_target_sampling_fails(self):
        # Customers has 20,000 unique IDs; Orders only references keys near the tail
        # at indices NOT hit by a 5,000-row stride-4 sample (indices % 4 != 0).
        orders = _tbl("orders", [("customer_id", "text")], table_id="t-ord")
        customers = _tbl("customers", [("customer_id", "text")], table_id="t-cust")

        all_customer_ids = [f"CUST-{idx:05d}" for idx in range(20_000)]
        # Pick 25 customer IDs at odd indices near the end (every single one would be
        # missed by both head(5000) and stride-4 sampling of 5000/20000!).
        tail_non_stride_ids = [f"CUST-{19_000 + 4 * k + 1:05d}" for k in range(25)]

        dfs = {
            "t-ord": pd.DataFrame({"customer_id": tail_non_stride_ids * 4}),
            "t-cust": pd.DataFrame({"customer_id": all_customer_ids}),
        }

        name_cands = detect_relationships([orders, customers])
        refined, refuted = refine_candidates_with_value_overlap(
            [orders, customers], name_cands, dfs
        )
        assert refuted == frozenset()
        assert len(refined) == 1
        assert refined[0].confidence == 0.99
        assert refined[0].detection_method == DETECTION_METHOD_VALUE_OVERLAP

    def test_sampled_large_source_against_complete_target_confirms_reliably(self):
        orders = _tbl("orders", [("customer_id", "text")], table_id="t-ord")
        customers = _tbl("customers", [("customer_id", "text")], table_id="t-cust")

        dfs = {
            "t-ord": pd.DataFrame({
                "customer_id": [f"C{i % 20:03d}" for i in range(2_000)],
            }),
            "t-cust": pd.DataFrame({
                "customer_id": [f"C{i:03d}" for i in range(50)],
            }),
        }

        name_cands = detect_relationships([orders, customers])
        # Cap complete rows at 500 so `orders` (2,000 rows) is stride-sampled (200 rows)
        # while `customers` (50 rows) remains complete (`is_complete = True`).
        refined, refuted = refine_candidates_with_value_overlap(
            [orders, customers],
            name_cands,
            dfs,
            max_complete_rows=500,
            max_source_sample_rows=200,
        )
        assert refuted == frozenset()
        assert len(refined) == 1
        assert refined[0].confidence == 0.99
        assert refined[0].detection_method == DETECTION_METHOD_VALUE_OVERLAP

    def test_incomplete_target_column_never_causes_false_refutation(self):
        orders = _tbl("orders", [("customer_id", "text")], table_id="t-ord")
        customers = _tbl("customers", [("customer_id", "text")], table_id="t-cust")

        # Customers exceeds max_complete_rows=500; Orders references keys missed by
        # Customers' stride sample (odd indices when stride is 1000 // 100 = 10).
        dfs = {
            "t-ord": pd.DataFrame({
                "customer_id": [f"CUST-{10 * k + 3:04d}" for k in range(20)],
            }),
            "t-cust": pd.DataFrame({
                "customer_id": [f"CUST-{i:04d}" for i in range(1_000)],
            }),
        }

        name_cands = detect_relationships([orders, customers])
        refined, refuted = refine_candidates_with_value_overlap(
            [orders, customers],
            name_cands,
            dfs,
            max_complete_rows=500,
            max_source_sample_rows=100,
        )
        # Must treat incomplete referenced target as INCONCLUSIVE (preserving 0.95)
        assert refuted == frozenset()
        assert len(refined) == 1
        assert refined[0].confidence == 0.95
        assert refined[0].detection_method == DETECTION_METHOD_NAME_SIMILARITY

    def test_sampled_source_with_low_sample_overlap_never_refutes_high_overlap_complete_dataset(self):
        # Construct an Orders table (1,000 rows) where the deterministic stride
        # sample (`max_complete_rows=500, max_source_sample_rows=50`) hits ONLY
        # invalid/orphan keys (0% sample overlap!), while the remaining 950 rows
        # contain 50 distinct valid customer keys (50 / 100 = 50% or 80 / 90 = 88.9%
        # true overlap in the complete dataset!).
        orders = _tbl("orders", [("customer_id", "text")], table_id="t-ord")
        customers = _tbl("customers", [("customer_id", "text")], table_id="t-cust")

        sample_indices = set(deterministic_stride_indices(1_000, 50))
        valid_ids = [f"CUST-{i:04d}" for i in range(100)]
        orphan_ids = [f"ORPHAN-{i:04d}" for i in range(10)]

        order_rows: list[str] = []
        valid_cursor = 0
        orphan_cursor = 0
        for row_idx in range(1_000):
            if row_idx in sample_indices:
                order_rows.append(orphan_ids[orphan_cursor % len(orphan_ids)])
                orphan_cursor += 1
            else:
                order_rows.append(valid_ids[valid_cursor % len(valid_ids)])
                valid_cursor += 1

        dfs = {
            "t-ord": pd.DataFrame({"customer_id": order_rows}),
            "t-cust": pd.DataFrame({"customer_id": valid_ids}),
        }
        name_cands = detect_relationships([orders, customers])

        # 1. Under sampling (`max_complete_rows=500`), sample overlap is 0 / 10 = 0.00!
        #    Must be INCONCLUSIVE (NEVER refuted, down-weighted, or deleted!).
        refined_sampled, refuted_sampled = refine_candidates_with_value_overlap(
            [orders, customers],
            name_cands,
            dfs,
            max_complete_rows=500,
            max_source_sample_rows=50,
        )
        assert refuted_sampled == frozenset()
        assert len(refined_sampled) == 1
        assert refined_sampled[0].confidence == 0.95
        assert refined_sampled[0].detection_method == DETECTION_METHOD_NAME_SIMILARITY

        # 2. With complete profiling (`max_complete_rows=2000`), true overlap is
        #    100 / 110 = 90.9% >= 80% -> CONFIRMED_BOOSTED (0.990, value_overlap)!
        refined_full, refuted_full = refine_candidates_with_value_overlap(
            [orders, customers],
            name_cands,
            dfs,
            max_complete_rows=2_000,
        )
        assert refuted_full == frozenset()
        assert len(refined_full) == 1
        assert refined_full[0].confidence == 0.99
        assert refined_full[0].detection_method == DETECTION_METHOD_VALUE_OVERLAP

    def test_truncated_historical_csv_never_becomes_complete_or_causes_false_refutation(self):
        # Historical CSV with 30 rows, parsed with `max_complete_rows=20`:
        # rows 0..19 (the truncated prefix) contain disjoint orphan keys,
        # while rows 20..29 contain valid matching keys!
        rows_csv = [" customer_id , amount "]
        for i in range(20):
            rows_csv.append(f"ORPHAN-{i:03d},10.0")
        for i in range(10):
            rows_csv.append(f"C{i:03d},20.0")
        csv_bytes = ("\n".join(rows_csv) + "\n").encode("utf-8")

        df_parsed, was_truncated = _parse_bounded_csv_columns(
            csv_bytes,
            {"customer_id"},
            max_complete_rows=20,
        )
        assert df_parsed is not None
        assert list(df_parsed.columns) == ["customer_id"]
        assert len(df_parsed) == 20
        assert was_truncated is True

        # A truncated DataFrame must NEVER produce `is_complete = True` or `is_reliable = True`
        prof = profile_series(
            df_parsed["customer_id"],
            NormalizationMode.TEXT,
            known_row_overflow=was_truncated,
            max_complete_rows=20,
        )
        assert prof.is_complete is False
        assert prof.is_prefix_truncated is True
        assert prof.is_reliable is False
        assert prof.unreliable_reason == "prefix_truncated"

        # End-to-end refinement must treat truncated CSV as INCONCLUSIVE (never refuted!)
        orders = _tbl("orders", [("customer_id", "text")], table_id="t-ord")
        customers = _tbl("customers", [("customer_id", "text")], table_id="t-cust")
        cands = detect_relationships([orders, customers])
        dfs = {
            "t-ord": df_parsed,
            "t-cust": pd.DataFrame({"customer_id": [f"C{i:03d}" for i in range(10)]}),
        }
        refined, refuted = refine_candidates_with_value_overlap(
            [orders, customers],
            cands,
            dfs,
            known_truncated_tables=frozenset({"t-ord"}),
            max_complete_rows=20,
        )
        assert refuted == frozenset()
        assert len(refined) == 1
        assert refined[0].confidence == 0.95
        assert refined[0].detection_method == DETECTION_METHOD_NAME_SIMILARITY

    def test_canonical_storage_direction_is_not_assumed_to_be_fk_direction(self):
        # Neither table name equals entity "customer", so P2.2.1 tie-breaks
        # lexicographically by table_id, placing `aaa-master` (500 unique PKs)
        # as `source_table_id` and `zzz-ledger` (60 rows across 6 FKs) as
        # `target_table_id`. Value overlap must recognize `aaa-master` as the
        # unique PK and compute 6/6 = 1.00 (NOT 6/500 = 0.012!).
        master = _tbl("dim_master", [("customer_id", "text")], table_id="aaa-master")
        ledger = _tbl("fact_ledger", [("customer_id", "text")], table_id="zzz-ledger")

        name_cands = detect_relationships([master, ledger])
        assert len(name_cands) == 1
        assert name_cands[0].source_table_id == "aaa-master"
        assert name_cands[0].target_table_id == "zzz-ledger"

        dfs = {
            "aaa-master": pd.DataFrame({
                "customer_id": [f"C{i:04d}" for i in range(500)],
            }),
            "zzz-ledger": pd.DataFrame({
                "customer_id": [f"C{i:04d}" for i in range(6)] * 10,
            }),
        }

        refined, refuted = refine_candidates_with_value_overlap(
            [master, ledger], name_cands, dfs
        )
        assert refuted == frozenset()
        assert len(refined) == 1
        assert refined[0].confidence == 0.99
        assert refined[0].detection_method == DETECTION_METHOD_VALUE_OVERLAP


# =========================================================================
# 3. Value Normalization, Precision Safety (> 2**53), Text & UUID Semantics
# =========================================================================

class TestValueNormalizationAndPrecision:

    def test_large_integers_above_2_pow_53_preserve_exact_low_bit_precision(self):
        base = MAX_SAFE_FLOAT_INT  # 2**53 == 9007199254740992
        # In float64, float(base) == float(base + 1) == 9007199254740992.0!
        assert float(base) == float(base + 1)

        s_odd = pd.Series([base + 1, base + 3, base + 5, base + 7, base + 9], dtype="int64")
        s_even = pd.Series([base, base + 2, base + 4, base + 6, base + 8], dtype="int64")

        prof_odd = profile_series(s_odd, NormalizationMode.NUMERIC)
        prof_even = profile_series(s_even, NormalizationMode.NUMERIC)

        assert prof_odd.is_reliable and prof_even.is_reliable
        assert prof_odd.distinct_values.isdisjoint(prof_even.distinct_values)

        # Disjoint low-bit snowflakes must be REFUTED, never collapsed via float!
        ev_disjoint = evaluate_candidate_profiles(0.95, prof_odd, prof_even)
        assert ev_disjoint.status is EvaluationStatus.REFUTED

        # Matching >2**53 snowflakes must be CONFIRMED_BOOSTED.
        s_odd_fk = pd.Series([base + 1, base + 3, base + 5, base + 7, base + 9] * 3, dtype="int64")
        prof_odd_fk = profile_series(s_odd_fk, NormalizationMode.NUMERIC)
        ev_match = evaluate_candidate_profiles(
            0.95, prof_odd_fk, prof_odd, semantic_referenced_side="target"
        )
        assert ev_match.status is EvaluationStatus.CONFIRMED_BOOSTED
        assert ev_match.confidence == 0.99

    def test_integer_valued_floats_match_integers_while_unsafe_large_floats_are_inconclusive(self):
        s_int = pd.Series([101, 102, 103, 104, 105], dtype="int64")
        s_nullable_float = pd.Series([101.0, np.nan, 102.0, 103.0, 104.0, 105.0, np.nan], dtype="float64")

        p_int = profile_series(s_int, NormalizationMode.NUMERIC)
        p_flt = profile_series(s_nullable_float, NormalizationMode.NUMERIC)
        ev = evaluate_candidate_profiles(0.87, p_flt, p_int, semantic_referenced_side="target")
        assert ev.status is EvaluationStatus.CONFIRMED_BOOSTED
        assert ev.confidence == 0.92

        # Float values >= 2**53 lost unit precision at ingestion -> must be INCONCLUSIVE
        s_unsafe_float = pd.Series(
            [float(MAX_SAFE_FLOAT_INT) * (i + 1) for i in range(5)], dtype="float64"
        )
        p_unsafe = profile_series(s_unsafe_float, NormalizationMode.NUMERIC)
        assert not p_unsafe.is_reliable
        assert p_unsafe.unreliable_reason == "unsafe_float_precision"

        ev_unsafe = evaluate_candidate_profiles(0.87, p_unsafe, p_int)
        assert ev_unsafe.status is EvaluationStatus.INCONCLUSIVE
        assert ev_unsafe.confidence == 0.87
        assert ev_unsafe.detection_method == DETECTION_METHOD_NAME_SIMILARITY

    def test_leading_zero_text_identifiers_are_preserved_distinctly(self):
        s_padded = pd.Series(["00101", "00102", "00103", "00104", "00105"])
        s_unpadded = pd.Series(["101", "102", "103", "104", "105"])

        p_pad = profile_series(s_padded, NormalizationMode.TEXT)
        p_unpad = profile_series(s_unpadded, NormalizationMode.TEXT)

        ev_mismatch = evaluate_candidate_profiles(0.95, p_pad, p_unpad)
        assert ev_mismatch.status is EvaluationStatus.REFUTED

        ev_exact = evaluate_candidate_profiles(0.95, p_pad, p_pad)
        assert ev_exact.status is EvaluationStatus.CONFIRMED_BOOSTED
        assert ev_exact.confidence == 0.99

    def test_case_sensitive_and_whitespace_sensitive_text_identifiers(self):
        s_upper = pd.Series(["KEY-01", "KEY-02", "KEY-03", "KEY-04", "KEY-05"])
        s_lower = pd.Series(["key-01", "key-02", "key-03", "key-04", "key-05"])
        s_trailing_space = pd.Series(["KEY-01 ", "KEY-02 ", "KEY-03 ", "KEY-04 ", "KEY-05 "])
        s_internal_space = pd.Series(["KEY  01", "KEY  02", "KEY  03", "KEY  04", "KEY  05"])
        s_single_space = pd.Series(["KEY 01", "KEY 02", "KEY 03", "KEY 04", "KEY 05"])

        p_up = profile_series(s_upper, NormalizationMode.TEXT)
        p_lo = profile_series(s_lower, NormalizationMode.TEXT)
        p_trail = profile_series(s_trailing_space, NormalizationMode.TEXT)
        p_int2 = profile_series(s_internal_space, NormalizationMode.TEXT)
        p_int1 = profile_series(s_single_space, NormalizationMode.TEXT)

        assert evaluate_candidate_profiles(0.95, p_up, p_lo).status is EvaluationStatus.REFUTED
        assert evaluate_candidate_profiles(0.95, p_up, p_trail).status is EvaluationStatus.REFUTED
        assert evaluate_candidate_profiles(0.95, p_int2, p_int1).status is EvaluationStatus.REFUTED

    def test_nulls_empty_strings_and_whitespace_only_strings_excluded_and_df_unmutated(self):
        df = pd.DataFrame({
            "customer_id": [None, "", "   ", "\t\n", " C101 ", "C102", np.nan],
        })
        snapshot_values = list(df["customer_id"])
        snapshot_cols = list(df.columns)

        prof = profile_series(df["customer_id"], NormalizationMode.TEXT)
        assert prof.non_null_count == 2
        assert prof.distinct_values == frozenset({" C101 ", "C102"})

        # Input DataFrame must never be mutated
        assert list(df.columns) == snapshot_cols
        for before, after in zip(snapshot_values, list(df["customer_id"])):
            if isinstance(before, float) and math.isnan(before):
                assert isinstance(after, float) and math.isnan(after)
            else:
                assert before == after

    def test_uuid_normalization_aligns_with_duckdb_uuid_and_varchar_join_semantics(self):
        uuids_lower = [f"550e8400-e29b-41d4-a716-44665544000{i}" for i in range(5)]
        uuids_upper = [u.upper() for u in uuids_lower]
        uuid_objs = [UUID(u) for u in uuids_lower]
        non_uuids = [f"CUST-{i:03d}" for i in range(5)]

        # 1. Plain string (`VARCHAR`) columns even when catalog labels one side `uuid`:
        #    DuckDB registers both as VARCHAR -> case-sensitive equality (0 rows for upper vs lower!).
        t_orders_str = _tbl("orders", [("customer_id", "text")], table_id="t-ord")
        t_cust_uuid_meta = _tbl("customers", [("customer_id", "uuid")], table_id="t-cust")
        cands = detect_relationships([t_orders_str, t_cust_uuid_meta])
        assert len(cands) == 1
        assert cands[0].confidence == 0.92  # 0.95 - 0.03 uuid/text adjustment

        con = duckdb.connect(":memory:")
        try:
            df_up = pd.DataFrame({"customer_id": uuids_upper})
            df_lo = pd.DataFrame({"customer_id": uuids_lower})
            con.register("v_up", df_up)
            con.register("v_lo", df_lo)
            assert con.execute("SELECT COUNT(*) FROM v_up JOIN v_lo ON v_up.customer_id = v_lo.customer_id").fetchone()[0] == 0

            # Must NOT lowercase VARCHAR identifiers -> upper vs lower is refuted (matches DuckDB 0 rows!)
            refined_mismatch, refuted_mismatch = refine_candidates_with_value_overlap(
                [t_orders_str, t_cust_uuid_meta],
                cands,
                {"t-ord": df_up, "t-cust": df_lo},
            )
            assert refined_mismatch == []
            assert len(refuted_mismatch) == 1

            # Exact-case VARCHAR UUID strings match in DuckDB -> boosted (0.92 + 0.05 = 0.97)
            refined_exact, refuted_exact = refine_candidates_with_value_overlap(
                [t_orders_str, t_cust_uuid_meta],
                cands,
                {"t-ord": df_lo, "t-cust": df_lo},
            )
            assert refuted_exact == frozenset()
            assert len(refined_exact) == 1
            assert refined_exact[0].confidence == 0.97
            assert refined_exact[0].detection_method == DETECTION_METHOD_VALUE_OVERLAP

            # 2. Native `uuid.UUID` objects (`UUID` in DuckDB) vs `VARCHAR` strings:
            #    DuckDB casts VARCHAR to UUID (case-insensitive) -> 5 rows match!
            df_native_uuid = pd.DataFrame({"customer_id": uuid_objs})
            con.register("u_native", df_native_uuid)
            assert con.execute("SELECT COUNT(*) FROM v_up JOIN u_native ON v_up.customer_id = u_native.customer_id").fetchone()[0] == 5

            refined_native, refuted_native = refine_candidates_with_value_overlap(
                [t_orders_str, t_cust_uuid_meta],
                cands,
                {"t-ord": df_up, "t-cust": df_native_uuid},
            )
            assert refuted_native == frozenset()
            assert len(refined_native) == 1
            assert refined_native[0].confidence == 0.97
            assert refined_native[0].detection_method == DETECTION_METHOD_VALUE_OVERLAP

            # Native UUID vs non-UUID strings (`C101`..): DuckDB fails ConversionException -> refuted!
            refined_non, refuted_non = refine_candidates_with_value_overlap(
                [t_orders_str, t_cust_uuid_meta],
                cands,
                {"t-ord": pd.DataFrame({"customer_id": non_uuids}), "t-cust": df_native_uuid},
            )
            assert refined_non == []
            assert len(refuted_non) == 1

            # Mixed valid UUIDs + 1 non-UUID string paired with native UUID -> boost suppressed
            # (DuckDB raises ConversionException on non-UUID strings during CAST to UUID).
            mixed_with_bad = uuids_upper + ["NOT-A-UUID"]
            p_mixed = profile_series(pd.Series(mixed_with_bad), select_normalization_mode("uuid", "text", has_native_uuid=True))
            p_native = profile_series(pd.Series(uuid_objs), select_normalization_mode("uuid", "text", has_native_uuid=True))
            ev_mixed = evaluate_candidate_profiles(0.92, p_mixed, p_native, semantic_referenced_side="target")
            assert ev_mixed.status is EvaluationStatus.CONFIRMED_UNCHANGED
            assert ev_mixed.confidence == 0.92
        finally:
            con.close()


# =========================================================================
# 4. Exact Scoring Boundaries (0.20, 0.50, 0.80), Filtering & Capping
# =========================================================================

class TestExactScoringBoundaries:

    @pytest.mark.parametrize(
        "shared_count,denom,base_conf,expected_status,expected_conf,expected_method",
        [
            # < 0.20 -> excluded / refuted (3/20 = 0.15; 2/15 = 0.1333)
            (3, 20, 0.95, EvaluationStatus.REFUTED, None, None),
            (2, 15, 0.95, EvaluationStatus.REFUTED, None, None),
            # Exact 0.20 boundary (4/20 = 0.20; 3/15 = 0.20) -> subtract 0.20
            (4, 20, 0.95, EvaluationStatus.DOWNWEIGHTED_KEPT, 0.75, DETECTION_METHOD_VALUE_OVERLAP),
            (3, 15, 0.85, EvaluationStatus.DOWNWEIGHTED_KEPT, 0.65, DETECTION_METHOD_VALUE_OVERLAP),
            # Exact 0.20 boundary falling below MIN_CONFIDENCE = 0.65 (0.82 - 0.20 = 0.62 < 0.65)
            (4, 20, 0.82, EvaluationStatus.REFUTED, None, None),
            # Just below 0.50 (9/20 = 0.45) -> subtract 0.20
            (9, 20, 0.95, EvaluationStatus.DOWNWEIGHTED_KEPT, 0.75, DETECTION_METHOD_VALUE_OVERLAP),
            # Exact 0.50 boundary (10/20 = 0.50) -> preserve original confidence & name_similarity
            (10, 20, 0.95, EvaluationStatus.CONFIRMED_UNCHANGED, 0.95, DETECTION_METHOD_NAME_SIMILARITY),
            # Just below 0.80 (15/20 = 0.75; 11/15 = 0.7333) -> preserve original
            (15, 20, 0.92, EvaluationStatus.CONFIRMED_UNCHANGED, 0.92, DETECTION_METHOD_NAME_SIMILARITY),
            (11, 15, 0.86, EvaluationStatus.CONFIRMED_UNCHANGED, 0.86, DETECTION_METHOD_NAME_SIMILARITY),
            # Exact 0.80 boundary (16/20 = 0.80; 12/15 = 0.80) -> +0.05 capped at 0.990
            (16, 20, 0.86, EvaluationStatus.CONFIRMED_BOOSTED, 0.91, DETECTION_METHOD_VALUE_OVERLAP),
            (12, 15, 0.95, EvaluationStatus.CONFIRMED_BOOSTED, 0.99, DETECTION_METHOD_VALUE_OVERLAP),
            # 1.00 overlap -> capped at 0.990
            (20, 20, 0.95, EvaluationStatus.CONFIRMED_BOOSTED, 0.99, DETECTION_METHOD_VALUE_OVERLAP),
        ],
    )
    def test_exact_heuristic_thresholds_and_caps(
        self,
        shared_count: int,
        denom: int,
        base_conf: float,
        expected_status: EvaluationStatus,
        expected_conf: float | None,
        expected_method: str | None,
    ):
        src_vals = [f"K{i:03d}" for i in range(denom)]
        tgt_vals = [f"K{i:03d}" for i in range(shared_count)] + [
            f"OTHER-{i:03d}" for i in range(denom - shared_count)
        ]
        p_src = profile_series(pd.Series(src_vals), NormalizationMode.TEXT)
        p_tgt = profile_series(pd.Series(tgt_vals), NormalizationMode.TEXT)

        ev = evaluate_candidate_profiles(
            base_conf, p_src, p_tgt, semantic_referenced_side="target"
        )
        assert ev.status is expected_status
        assert ev.confidence == expected_conf
        assert ev.detection_method == expected_method


# =========================================================================
# 5. Repeated Values, Insufficient Distinct Evidence & Low-Cardinality Lookups
# =========================================================================

class TestDistinctEvidenceAndLowCardinality:

    def test_repeated_single_value_neither_refutes_nor_boosts(self):
        # 25 rows of a single repeated key on each side (D = 1 < 3)
        p_a = profile_series(pd.Series(["C101"] * 25), NormalizationMode.TEXT)
        p_b_same = profile_series(pd.Series(["C101"] * 25), NormalizationMode.TEXT)
        p_b_diff = profile_series(pd.Series(["X999"] * 25), NormalizationMode.TEXT)

        ev_same = evaluate_candidate_profiles(0.95, p_a, p_b_same)
        assert ev_same.status is EvaluationStatus.INCONCLUSIVE
        assert ev_same.confidence == 0.95
        assert ev_same.detection_method == DETECTION_METHOD_NAME_SIMILARITY

        ev_diff = evaluate_candidate_profiles(0.95, p_a, p_b_diff)
        assert ev_diff.status is EvaluationStatus.INCONCLUSIVE
        assert ev_diff.confidence == 0.95
        assert ev_diff.detection_method == DETECTION_METHOD_NAME_SIMILARITY

    def test_genuine_small_lookup_table_preserved_while_weak_low_cardinality_boost_suppressed(self):
        # 3-row lookup table `tiers` (1, 2, 3) referenced by 30-row `customers.tier_id`
        customers = _tbl("customers", [("tier_id", "integer")], table_id="t-cust")
        tiers = _tbl("tiers", [("tier_id", "integer")], table_id="t-tiers")
        cands = detect_relationships([customers, tiers])
        assert len(cands) == 1

        dfs = {
            "t-cust": pd.DataFrame({"tier_id": [1, 2, 3] * 10}),
            "t-tiers": pd.DataFrame({"tier_id": [1, 2, 3]}),
        }
        refined, refuted = refine_candidates_with_value_overlap([customers, tiers], cands, dfs)
        # Preserved (not invalidated!), boost suppressed because |I| = 3 < 5
        assert refuted == frozenset()
        assert len(refined) == 1
        assert refined[0].confidence == 0.95
        assert refined[0].detection_method == DETECTION_METHOD_NAME_SIMILARITY

        # Two 60-row fact tables repeating 6 low-cardinality codes (`max(uniqueness) = 0.10 < 0.50`)
        p_low_a = profile_series(pd.Series([1, 2, 3, 4, 5, 6] * 10), NormalizationMode.NUMERIC)
        p_low_b = profile_series(pd.Series([1, 2, 3, 4, 5, 6] * 10), NormalizationMode.NUMERIC)
        ev_low = evaluate_candidate_profiles(0.95, p_low_a, p_low_b)
        assert ev_low.status is EvaluationStatus.CONFIRMED_UNCHANGED
        assert ev_low.confidence == 0.95
        assert ev_low.detection_method == DETECTION_METHOD_NAME_SIMILARITY


# =========================================================================
# 6. Missing Files, Parse Failures & Resource Limits Without False Refutation
# =========================================================================

class TestMissingFilesAndResourceLimits:

    def _seed_two_tables_and_existing_rel(self, store: FakeSupabaseStore, ws_id: str):
        t1, t2 = str(uuid4()), str(uuid4())
        f1, f2 = str(uuid4()), str(uuid4())
        store.tables["catalog_tables"].extend([
            {"id": t1, "workspace_id": ws_id, "file_id": f1, "name": "orders", "row_count": 5, "source_sheet": None},
            {"id": t2, "workspace_id": ws_id, "file_id": f2, "name": "customers", "row_count": 5, "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_id, "table_id": t1, "name": "customer_id", "data_type": "text"},
            {"id": "c2", "workspace_id": ws_id, "table_id": t2, "name": "customer_id", "data_type": "text"},
        ])
        store.tables["relationships"].append({
            "id": "rel-existing",
            "workspace_id": ws_id,
            "source_table_id": t1,
            "source_column": "customer_id",
            "target_table_id": t2,
            "target_column": "customer_id",
            "confidence": 0.99,
            "detection_method": "value_overlap",
            "confirmed": False,
        })
        return t1, t2, f1, f2

    def test_unavailable_storage_blob_preserves_existing_value_overlap_relationship(self):
        ws_id = str(uuid4())
        store = FakeSupabaseStore()
        _t1, _t2, f1, f2 = self._seed_two_tables_and_existing_rel(store, ws_id)
        h1, h2 = "1" * 64, "2" * 64
        store.tables["files"].extend([
            {"id": f1, "workspace_id": ws_id, "filename": "orders.csv", "content_hash": h1, "storage_path": f"{ws_id}/{h1}/orders.csv", "size_bytes": 100, "state": "READY"},
            {"id": f2, "workspace_id": ws_id, "filename": "customers.csv", "content_hash": h2, "storage_path": f"{ws_id}/{h2}/customers.csv", "size_bytes": 100, "state": "READY"},
        ])

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=FileNotFoundError("blob missing")),
        ):
            summary = detect_and_persist_relationships(ws_id, jwt="ws-jwt")

        assert summary.deleted == 0
        assert summary.updated == 0
        assert summary.skipped_protected == 1
        assert len(store.tables["relationships"]) == 1
        assert store.tables["relationships"][0]["confidence"] == 0.99
        assert store.tables["relationships"][0]["detection_method"] == "value_overlap"

    def test_oversized_historical_file_exceeding_byte_limit_is_inconclusive_not_refuted(self):
        ws_id = str(uuid4())
        store = FakeSupabaseStore()
        _t1, _t2, f1, f2 = self._seed_two_tables_and_existing_rel(store, ws_id)
        # Declare f2 larger than 5 MB default cap -> fetch_file must NOT even be called for f2!
        h1, h2 = "1" * 64, "2" * 64
        store.tables["files"].extend([
            {"id": f1, "workspace_id": ws_id, "filename": "orders.csv", "content_hash": h1, "storage_path": f"{ws_id}/{h1}/orders.csv", "size_bytes": 80, "state": "READY"},
            {"id": f2, "workspace_id": ws_id, "filename": "customers.csv", "content_hash": h2, "storage_path": f"{ws_id}/{h2}/customers.csv", "size_bytes": 50 * 1024 * 1024, "state": "READY"},
        ])
        store.storage[f"{ws_id}/{h1}/orders.csv"] = b"customer_id\nC1\nC2\nC3\nC4\nC5\n"

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})),
            patch("app.catalog.relationship_detection.fetch_file", wraps=store.download) as spy_fetch,
        ):
            summary = detect_and_persist_relationships(ws_id, jwt="ws-jwt")

        # Only f1 fetched; oversized f2 skipped before download; existing relationship untouched!
        assert spy_fetch.call_count == 1
        assert summary.deleted == 0
        assert len(store.tables["relationships"]) == 1
        assert store.tables["relationships"][0]["confidence"] == 0.99

    def test_excel_zip_uncompressed_preflight_blocks_openpyxl_and_preserves_inconclusive(self):
        xlsx_bytes = _build_xlsx_bytes([
            (
                "Customers",
                [["customer_id"]] + [[f"C{i:03d}"] for i in range(50)],
            )
        ])
        # Direct preflight verification: small valid workbook passes default 50 MB cap,
        # fails a tight uncompressed cap or entry cap before openpyxl ever opens it.
        assert _preflight_excel_zip(xlsx_bytes) == (True, None)
        assert _preflight_excel_zip(xlsx_bytes, max_uncompressed_bytes=100) == (
            False,
            "zip_uncompressed_size_exceeded",
        )
        assert _preflight_excel_zip(xlsx_bytes, max_entries=1) == (
            False,
            "zip_entry_count_exceeded",
        )

        # Integration through `_load_candidate_table_dataframes`: openpyxl.load_workbook
        # must NEVER be invoked when ZIP preflight rejects the archive!
        ws_id = str(uuid4())
        store = FakeSupabaseStore()
        t1, t2 = str(uuid4()), str(uuid4())
        f1, f2 = str(uuid4()), str(uuid4())
        h1, h2 = "1" * 64, "2" * 64
        p1 = store.upload(ws_id, h1, "orders.csv", b"customer_id\nC001\nC002\nC003\nC004\nC005\n")
        p2 = store.upload(ws_id, h2, "customers.xlsx", xlsx_bytes)
        store.tables["files"].extend([
            {"id": f1, "workspace_id": ws_id, "filename": "orders.csv", "content_hash": h1, "storage_path": p1, "size_bytes": 60, "state": "READY"},
            {"id": f2, "workspace_id": ws_id, "filename": "customers.xlsx", "content_hash": h2, "storage_path": p2, "size_bytes": len(xlsx_bytes), "state": "READY"},
        ])
        tables = [
            _tbl("orders", [("customer_id", "text")], workspace_id=ws_id, table_id=t1, file_id=f1),
            _tbl("customers", [("customer_id", "text")], workspace_id=ws_id, table_id=t2, source_sheet="Customers", file_id=f2),
        ]
        cands = detect_relationships(tables, workspace_id=ws_id)

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
            patch("app.catalog.relationship_detection.openpyxl.load_workbook") as spy_open,
        ):
            loaded_dfs, truncated = _load_candidate_table_dataframes(
                ws_id,
                "ws-jwt",
                tables,
                cands,
                max_excel_uncompressed_bytes=100,
            )

        assert spy_open.call_count == 0
        assert t1 in loaded_dfs
        assert t2 not in loaded_dfs
        assert truncated == frozenset()

        # Downstream refinement keeps candidate INCONCLUSIVE (never refuted!)
        refined, refuted = refine_candidates_with_value_overlap(tables, cands, loaded_dfs)
        assert refuted == frozenset()
        assert len(refined) == 1
        assert refined[0].confidence == 0.95
        assert refined[0].detection_method == DETECTION_METHOD_NAME_SIMILARITY

    def test_candidate_workload_cap_leaves_overflow_candidates_inconclusive(self):
        t1 = _tbl("orders", [("customer_id", "text"), ("account_id", "text")], table_id="t1")
        t2 = _tbl("customers", [("customer_id", "text"), ("account_id", "text")], table_id="t2")
        cands = detect_relationships([t1, t2])
        assert len(cands) == 2

        # Disjoint values for both columns, but max_candidates_evaluated=1 evaluates only the first!
        dfs = {
            "t1": pd.DataFrame({
                "customer_id": [f"A{i}" for i in range(6)],
                "account_id": [f"X{i}" for i in range(6)],
            }),
            "t2": pd.DataFrame({
                "customer_id": [f"B{i}" for i in range(6)],
                "account_id": [f"Y{i}" for i in range(6)],
            }),
        }
        refined, refuted = refine_candidates_with_value_overlap(
            [t1, t2], cands, dfs, max_candidates_evaluated=1
        )
        assert len(refuted) == 1
        assert len(refined) == 1
        assert refined[0].detection_method == DETECTION_METHOD_NAME_SIMILARITY


# =========================================================================
# 7. Persistence, Explicit Refutation Cleanup & Concurrency Protection
# =========================================================================

class TestPersistenceAndConcurrencySafety:

    def test_explicit_refutation_deletes_stale_unconfirmed_row_even_when_all_candidates_refuted(self):
        ws_id = str(uuid4())
        store = FakeSupabaseStore()
        t1, t2 = str(uuid4()), str(uuid4())
        f1, f2 = str(uuid4()), str(uuid4())
        store.tables["catalog_tables"].extend([
            {"id": t1, "workspace_id": ws_id, "file_id": f1, "name": "orders", "source_sheet": None},
            {"id": t2, "workspace_id": ws_id, "file_id": f2, "name": "customers", "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_id, "table_id": t1, "name": "customer_id", "data_type": "text"},
            {"id": "c2", "workspace_id": ws_id, "table_id": t2, "name": "customer_id", "data_type": "text"},
        ])
        # Pre-existing stale unconfirmed name_similarity row
        store.tables["relationships"].append({
            "id": "rel-stale",
            "workspace_id": ws_id,
            "source_table_id": t1,
            "source_column": "customer_id",
            "target_table_id": t2,
            "target_column": "customer_id",
            "confidence": 0.95,
            "detection_method": "name_similarity",
            "confirmed": False,
        })
        h1, h2 = "1" * 64, "2" * 64
        p1 = store.upload(ws_id, h1, "orders.csv", b"customer_id\nA1\nA2\nA3\nA4\nA5\n")
        p2 = store.upload(ws_id, h2, "customers.csv", b"customer_id\nZ1\nZ2\nZ3\nZ4\nZ5\n")
        store.tables["files"].extend([
            {"id": f1, "workspace_id": ws_id, "filename": "orders.csv", "content_hash": h1, "storage_path": p1, "size_bytes": 40, "state": "READY"},
            {"id": f2, "workspace_id": ws_id, "filename": "customers.csv", "content_hash": h2, "storage_path": p2, "size_bytes": 40, "state": "READY"},
        ])

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
        ):
            summary = detect_and_persist_relationships(ws_id, jwt="ws-jwt")

        assert summary.detected == ()
        assert summary.deleted == 1
        assert store.tables["relationships"] == []

    def test_confirmed_and_manual_rows_never_deleted_even_on_zero_overlap(self):
        ws_id = str(uuid4())
        store = FakeSupabaseStore()
        t1, t2 = str(uuid4()), str(uuid4())
        store.tables["catalog_tables"].extend([
            {"id": t1, "workspace_id": ws_id, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t2, "workspace_id": ws_id, "file_id": "f2", "name": "customers", "source_sheet": None},
        ])
        store.tables["relationships"].append({
            "id": "rel-confirmed",
            "workspace_id": ws_id,
            "source_table_id": t1,
            "source_column": "customer_id",
            "target_table_id": t2,
            "target_column": "customer_id",
            "confidence": 0.95,
            "detection_method": "name_similarity",
            "confirmed": True,
        })

        refuted_key = _unordered_pair_key(t1, "customer_id", t2, "customer_id")
        with patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})):
            summary = persist_relationships(
                ws_id,
                [],
                jwt="ws-jwt",
                authorized_table_ids=frozenset({t1, t2}),
                refuted_pairs=[refuted_key],
            )

        assert summary.deleted == 0
        assert summary.skipped_protected == 1
        assert len(store.tables["relationships"]) == 1
        assert store.tables["relationships"][0]["confirmed"] is True

    def test_db_mutation_filters_protect_against_concurrent_confirmation_and_manual_edit(self):
        ws_id = str(uuid4())
        store = FakeSupabaseStore()
        t1, t2, t3 = str(uuid4()), str(uuid4()), str(uuid4())
        store.tables["catalog_tables"].extend([
            {"id": t1, "workspace_id": ws_id, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t2, "workspace_id": ws_id, "file_id": "f2", "name": "customers", "source_sheet": None},
            {"id": t3, "workspace_id": ws_id, "file_id": "f3", "name": "vendors", "source_sheet": None},
        ])
        # Initially unconfirmed automated rows at SELECT time
        store.tables["relationships"].extend([
            {
                "id": "rel-to-update",
                "workspace_id": ws_id,
                "source_table_id": t1,
                "source_column": "customer_id",
                "target_table_id": t2,
                "target_column": "customer_id",
                "confidence": 0.95,
                "detection_method": "name_similarity",
                "confirmed": False,
            },
            {
                "id": "rel-to-delete",
                "workspace_id": ws_id,
                "source_table_id": t1,
                "source_column": "vendor_id",
                "target_table_id": t3,
                "target_column": "vendor_id",
                "confidence": 0.95,
                "detection_method": "name_similarity",
                "confirmed": False,
            },
        ])

        base_client = store.rls_for({ws_id})
        orig_table_fn = base_client.table

        class RacingClient:
            """Simulates a concurrent user confirming/manual-editing rows right after SELECT."""

            def table(self, name: str):
                qb = orig_table_fn(name)
                orig_exec = qb.execute

                def _exec_with_race():
                    res = orig_exec()
                    if name == "relationships" and qb._op == "select":
                        # Concurrently confirm `rel-to-update` and mark `rel-to-delete` as `manual`!
                        store.tables["relationships"][0]["confirmed"] = True
                        store.tables["relationships"][0]["confidence"] = 1.0
                        store.tables["relationships"][1]["detection_method"] = "manual"
                    return res

                qb.execute = _exec_with_race
                return qb

        upgrade_cand = RelationshipCandidate(
            workspace_id=ws_id,
            source_table_id=t1,
            source_column="customer_id",
            target_table_id=t2,
            target_column="customer_id",
            confidence=0.99,
            detection_method=DETECTION_METHOD_VALUE_OVERLAP,
        )
        refuted_vendor = _unordered_pair_key(t1, "vendor_id", t3, "vendor_id")

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=RacingClient()),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
        ):
            summary = persist_relationships(
                ws_id,
                [upgrade_cand],
                jwt="ws-jwt",
                authorized_table_ids=frozenset({t1, t2, t3}),
                refuted_pairs=[refuted_vendor],
            )

        # Both DB mutations must be blocked by the server-side `confirmed = False`
        # and `detection_method IN (...)` filters!
        assert summary.updated == 0
        assert summary.deleted == 0
        assert summary.skipped_protected == 2
        assert len(store.tables["relationships"]) == 2
        assert store.tables["relationships"][0]["confirmed"] is True
        assert store.tables["relationships"][0]["confidence"] == 1.0
        assert store.tables["relationships"][1]["detection_method"] == "manual"

    def test_concurrent_value_overlap_upgrade_blocks_stale_name_similarity_update(self):
        ws_id = str(uuid4())
        store = FakeSupabaseStore()
        t1, t2 = str(uuid4()), str(uuid4())
        store.tables["catalog_tables"].extend([
            {"id": t1, "workspace_id": ws_id, "file_id": "f1", "name": "orders", "source_sheet": None},
            {"id": t2, "workspace_id": ws_id, "file_id": "f2", "name": "customers", "source_sheet": None},
        ])
        store.tables["relationships"].append({
            "id": "rel-race",
            "workspace_id": ws_id,
            "source_table_id": t1,
            "source_column": "customer_id",
            "target_table_id": t2,
            "target_column": "customer_id",
            "confidence": 0.70,
            "detection_method": "name_similarity",
            "confirmed": False,
        })

        base_client = store.rls_for({ws_id})
        orig_table_fn = base_client.table

        class RacingUpgradeClient:
            def table(self, name: str):
                qb = orig_table_fn(name)
                orig_exec = qb.execute

                def _exec():
                    res = orig_exec()
                    if name == "relationships" and qb._op == "select":
                        # Another concurrent run upgrades the row to value_overlap (0.99)
                        store.tables["relationships"][0]["detection_method"] = "value_overlap"
                        store.tables["relationships"][0]["confidence"] = 0.99
                    return res

                qb.execute = _exec
                return qb

        stale_name_cand = RelationshipCandidate(
            workspace_id=ws_id,
            source_table_id=t1,
            source_column="customer_id",
            target_table_id=t2,
            target_column="customer_id",
            confidence=0.95,
            detection_method=DETECTION_METHOD_NAME_SIMILARITY,
        )
        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=RacingUpgradeClient()),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
        ):
            summary = persist_relationships(
                ws_id,
                [stale_name_cand],
                jwt="ws-jwt",
                authorized_table_ids=frozenset({t1, t2}),
            )

        # DB-side `.eq("detection_method", "name_similarity")` blocks overwriting `value_overlap`!
        assert summary.updated == 0
        assert summary.skipped_protected == 1
        assert store.tables["relationships"][0]["detection_method"] == "value_overlap"
        assert store.tables["relationships"][0]["confidence"] == 0.99


# =========================================================================
# 8. Cross-Format Integration, Security, Single-Download & Idempotency
# =========================================================================

class TestCrossFormatSecurityAndIdempotency:

    def test_csv_to_csv_overlap_boost_refutation_and_idempotency(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        store = FakeSupabaseStore()
        fake_create = _wire_upload_mocks(store, ws_id, user_id)

        customers_csv = (
            b"customer_id,customer_name\n"
            b"C101,Aarav\nC102,Diya\nC103,Kabir\nC104,Myra\nC105,Vihaan\nC106,Riya\n"
        )
        orders_matching_csv = (
            b"order_id,customer_id\n"
            b"O1,C101\nO2,C102\nO3,C103\nO4,C104\nO5,C105\nO6,C101\n"
        )
        legacy_disjoint_csv = (
            b"legacy_id,customer_id\n"
            b"L1,Z901\nL2,Z902\nL3,Z903\nL4,Z904\nL5,Z905\n"
        )

        rls = store.rls_for({ws_id})
        svc = store.service()

        with (
            patch("app.api.files.rls_client", return_value=rls),
            patch("app.api.files.service_client", return_value=svc),
            patch("app.api.files.upload_file", side_effect=store.upload),
            patch("app.api.files.create_catalog_entry", side_effect=fake_create),
            patch("app.catalog.relationship_detection.rls_client", return_value=rls),
            patch("app.catalog.relationship_detection.service_client", return_value=svc),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
        ):
            client = _make_files_test_client(user_id=user_id, jwt="ws-jwt")
            assert client.post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("customers.csv", customers_csv, "text/csv")},
            ).status_code == 201
            assert client.post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("orders.csv", orders_matching_csv, "text/csv")},
            ).status_code == 201
            assert client.post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("legacy.csv", legacy_disjoint_csv, "text/csv")},
            ).status_code == 201

            # Re-run full workspace detection to verify zero-write idempotency
            rerun = detect_and_persist_relationships(ws_id, jwt="ws-jwt")

        tables_by_name = {t["name"]: t for t in store.tables["catalog_tables"]}
        # Only orders -> customers survives; disjoint legacy.customer_id is excluded!
        assert len(store.tables["relationships"]) == 1
        rel = store.tables["relationships"][0]
        assert rel["source_table_id"] == tables_by_name["orders"]["id"]
        assert rel["target_table_id"] == tables_by_name["customers"]["id"]
        assert rel["confidence"] == 0.99
        assert rel["detection_method"] == "value_overlap"

        assert rerun.inserted == 0
        assert rerun.updated == 0
        assert rerun.deleted == 0
        assert rerun.skipped_unchanged == 1

    def test_excel_to_excel_and_csv_to_excel_respect_exact_source_sheet_and_download_once(self):
        ws_id = str(uuid4())
        user_id = str(uuid4())
        store = FakeSupabaseStore()
        fake_create = _wire_upload_mocks(store, ws_id, user_id)

        # Exact worksheet names with spaces/punctuation that differ from slugified table names
        master_xlsx = _build_xlsx_bytes([
            (
                "Customers & Accounts",
                [
                    ["customer_id", "region"],
                    ["C101", "West"],
                    ["C102", "North"],
                    ["C103", "South"],
                    ["C104", "East"],
                    ["C105", "West"],
                ],
            ),
            (
                "  Products  ",
                [
                    ["sku", "price"],
                    ["SKU-1", 10.0],
                    ["SKU-2", 20.0],
                    ["SKU-3", 30.0],
                    ["SKU-4", 40.0],
                    ["SKU-5", 50.0],
                ],
            ),
        ])
        sales_csv = (
            b"sale_id,customer_id,product_sku\n"
            b"S1,C101,SKU-1\nS2,C102,SKU-2\nS3,C103,SKU-3\nS4,C104,SKU-4\nS5,C105,SKU-5\n"
        )

        rls = store.rls_for({ws_id})
        svc = store.service()

        with (
            patch("app.api.files.rls_client", return_value=rls),
            patch("app.api.files.service_client", return_value=svc),
            patch("app.api.files.upload_file", side_effect=store.upload),
            patch("app.api.files.create_catalog_entry", side_effect=fake_create),
            patch("app.catalog.relationship_detection.rls_client", return_value=rls),
            patch("app.catalog.relationship_detection.service_client", return_value=svc),
            patch("app.catalog.relationship_detection.fetch_file", wraps=store.download) as spy_fetch,
        ):
            client = _make_files_test_client(user_id=user_id, jwt="ws-jwt")
            r1 = client.post(
                f"/workspaces/{ws_id}/files",
                files={
                    "file": (
                        "master.xlsx",
                        master_xlsx,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
            assert r1.status_code == 201
            assert spy_fetch.call_count == 0  # Same-workbook upload uses preloaded DataFrames!

            r2 = client.post(
                f"/workspaces/{ws_id}/files",
                files={"file": ("sales.csv", sales_csv, "text/csv")},
            )
            assert r2.status_code == 201
            # Historical 2-sheet master.xlsx must be downloaded ONCE, not twice!
            assert spy_fetch.call_count == 1

        rels = sorted(store.tables["relationships"], key=lambda r: r["source_column"])
        assert len(rels) == 2
        # 1) sales.customer_id -> master_customers_accounts.customer_id (0.95 -> 0.99)
        assert rels[0]["source_column"] == "customer_id"
        assert rels[0]["confidence"] == 0.99
        assert rels[0]["detection_method"] == "value_overlap"
        # 2) sales.product_sku -> master_product_catalog_v2.sku (0.85 -> 0.90)
        assert rels[1]["source_column"] == "product_sku"
        assert rels[1]["target_column"] == "sku"
        assert rels[1]["confidence"] == 0.90
        assert rels[1]["detection_method"] == "value_overlap"

    def test_cross_workbook_excel_to_excel_and_workspace_isolation(self):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        user_a = str(uuid4())
        user_b = str(uuid4())
        store = FakeSupabaseStore()
        fake_create_a = _wire_upload_mocks(store, ws_a, user_a)
        _wire_upload_mocks(store, ws_b, user_b)

        wb_customers = _build_xlsx_bytes([
            (
                "Customers",
                [
                    ["customer_id", "customer_name"],
                    ["C101", "Aarav"],
                    ["C102", "Diya"],
                    ["C103", "Kabir"],
                    ["C104", "Myra"],
                    ["C105", "Vihaan"],
                ],
            )
        ])
        wb_orders_matching = _build_xlsx_bytes([
            (
                "Orders",
                [
                    ["order_id", "customer_id"],
                    ["O1", "C101"],
                    ["O2", "C102"],
                    ["O3", "C103"],
                    ["O4", "C104"],
                    ["O5", "C105"],
                ],
            )
        ])
        wb_ws_b_orders = _build_xlsx_bytes([
            (
                "Orders",
                [
                    ["order_id", "customer_id"],
                    ["B1", "C101"],
                    ["B2", "C102"],
                    ["B3", "C103"],
                    ["B4", "C104"],
                    ["B5", "C105"],
                ],
            )
        ])

        svc = store.service()

        # Upload Customers workbook + Orders workbook in ws_a
        rls_a = store.rls_for({ws_a})
        with (
            patch("app.api.files.rls_client", return_value=rls_a),
            patch("app.api.files.service_client", return_value=svc),
            patch("app.api.files.upload_file", side_effect=store.upload),
            patch("app.api.files.create_catalog_entry", side_effect=fake_create_a),
            patch("app.catalog.relationship_detection.rls_client", return_value=rls_a),
            patch("app.catalog.relationship_detection.service_client", return_value=svc),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
        ):
            client_a = _make_files_test_client(user_id=user_a, jwt="jwt-a")
            assert client_a.post(
                f"/workspaces/{ws_a}/files",
                files={"file": ("customers.xlsx", wb_customers, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            ).status_code == 201
            assert client_a.post(
                f"/workspaces/{ws_a}/files",
                files={"file": ("orders.xlsx", wb_orders_matching, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            ).status_code == 201

        # Upload Orders workbook with identical customer_id values in ws_b -> must NOT link to ws_a!
        rls_b = store.rls_for({ws_b})
        with (
            patch("app.api.files.rls_client", return_value=rls_b),
            patch("app.api.files.service_client", return_value=svc),
            patch("app.api.files.upload_file", side_effect=store.upload),
            patch("app.api.files.create_catalog_entry", side_effect=fake_create_a),
            patch("app.catalog.relationship_detection.rls_client", return_value=rls_b),
            patch("app.catalog.relationship_detection.service_client", return_value=svc),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
        ):
            client_b = _make_files_test_client(user_id=user_b, jwt="jwt-b")
            assert client_b.post(
                f"/workspaces/{ws_b}/files",
                files={"file": ("orders.xlsx", wb_ws_b_orders, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            ).status_code == 201

        assert len(store.tables["relationships"]) == 1
        rel = store.tables["relationships"][0]
        assert rel["workspace_id"] == ws_a
        assert rel["confidence"] == 0.99
        assert rel["detection_method"] == "value_overlap"

    @pytest.mark.parametrize(
        "bad_file_row_fn",
        [
            lambda ws_a, ws_b: {"filename": "customers.csv", "content_hash": "b" * 64, "storage_path": f"{ws_b}/{'b' * 64}/customers.csv", "state": "READY"},
            lambda ws_a, ws_b: {"filename": "customers.csv", "content_hash": "b" * 64, "storage_path": f"{ws_a}/../{ws_b}/customers.csv", "state": "READY"},
            lambda ws_a, ws_b: {"filename": "customers.csv", "content_hash": "b" * 64, "storage_path": f"/{ws_a}/{'b' * 64}/customers.csv", "state": "READY"},
            lambda ws_a, ws_b: {"filename": "customers.csv", "content_hash": "b" * 64, "storage_path": f"{ws_a}\\{'b' * 64}\\customers.csv", "state": "READY"},
            lambda ws_a, ws_b: {"filename": "customers.csv", "content_hash": "b" * 64, "storage_path": f"{ws_a}/{'b' * 64}/other_name.csv", "state": "READY"},
            lambda ws_a, ws_b: {"filename": "customers.csv", "content_hash": "b" * 64, "storage_path": f"{ws_a}/{'c' * 64}/customers.csv", "state": "READY"},
            lambda ws_a, ws_b: {"filename": "customers.csv", "content_hash": "not_a_sha256_digest", "storage_path": f"{ws_a}/not_a_sha256_digest/customers.csv", "state": "READY"},
            lambda ws_a, ws_b: {"filename": "customers.csv", "content_hash": None, "storage_path": f"{ws_a}/{'b' * 64}/customers.csv", "state": "READY"},
            lambda ws_a, ws_b: {"filename": None, "content_hash": "b" * 64, "storage_path": f"{ws_a}/{'b' * 64}/customers.csv", "state": "READY"},
            lambda ws_a, ws_b: {"filename": "../customers.csv", "content_hash": "b" * 64, "storage_path": f"{ws_a}/{'b' * 64}/../customers.csv", "state": "READY"},
        ],
    )
    def test_unauthorized_or_malformed_storage_path_rejected_before_fetch(self, bad_file_row_fn):
        ws_a = str(uuid4())
        ws_b = str(uuid4())
        t1, t2 = str(uuid4()), str(uuid4())
        f1, f2 = str(uuid4()), str(uuid4())
        ok_hash = "a" * 64

        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t1, "workspace_id": ws_a, "file_id": f1, "name": "orders", "source_sheet": None},
            {"id": t2, "workspace_id": ws_a, "file_id": f2, "name": "customers", "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_a, "table_id": t1, "name": "customer_id", "data_type": "text"},
            {"id": "c2", "workspace_id": ws_a, "table_id": t2, "name": "customer_id", "data_type": "text"},
        ])
        bad_row = {"id": f2, "workspace_id": ws_a, "size_bytes": 50, **bad_file_row_fn(ws_a, ws_b)}
        store.tables["files"].extend([
            {"id": f1, "workspace_id": ws_a, "filename": "orders.csv", "content_hash": ok_hash, "storage_path": f"{ws_a}/{ok_hash}/orders.csv", "size_bytes": 50, "state": "READY"},
            bad_row,
        ])

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_a})),
            patch("app.catalog.relationship_detection.fetch_file") as spy_fetch,
        ):
            with pytest.raises(RelationshipDetectionError):
                detect_and_persist_relationships(ws_a, jwt="jwt-a")
            assert spy_fetch.call_count == 0

    def test_missing_state_file_record_cannot_trigger_privileged_download(self):
        ws_a = str(uuid4())
        t1, t2 = str(uuid4()), str(uuid4())
        f1, f2 = str(uuid4()), str(uuid4())

        store = FakeSupabaseStore()
        store.tables["catalog_tables"].extend([
            {"id": t1, "workspace_id": ws_a, "file_id": f1, "name": "orders", "source_sheet": None},
            {"id": t2, "workspace_id": ws_a, "file_id": f2, "name": "customers", "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_a, "table_id": t1, "name": "customer_id", "data_type": "text"},
            {"id": "c2", "workspace_id": ws_a, "table_id": t2, "name": "customer_id", "data_type": "text"},
        ])
        h1, h2 = "1" * 64, "2" * 64
        store.tables["files"].extend([
            {"id": f1, "workspace_id": ws_a, "filename": "orders.csv", "content_hash": h1, "storage_path": f"{ws_a}/{h1}/orders.csv", "size_bytes": 50, "state": None},
            {"id": f2, "workspace_id": ws_a, "filename": "customers.csv", "content_hash": h2, "storage_path": f"{ws_a}/{h2}/customers.csv", "size_bytes": 50, "state": "PROCESSING"},
        ])

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_a})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
            patch("app.catalog.relationship_detection.fetch_file") as spy_fetch,
        ):
            summary = detect_and_persist_relationships(ws_a, jwt="jwt-a")

        assert spy_fetch.call_count == 0
        assert summary.inserted == 1
        assert store.tables["relationships"][0]["detection_method"] == "name_similarity"

    def test_logs_never_expose_raw_dataset_values_even_on_refutation_or_parse_failure(self, caplog):
        ws_id = str(uuid4())
        store = FakeSupabaseStore()
        t1, t2 = str(uuid4()), str(uuid4())
        f1, f2 = str(uuid4()), str(uuid4())
        secret_a = "SENSITIVE_KEY_ALPHA_99182"
        secret_b = "SENSITIVE_KEY_BRAVO_77410"

        store.tables["catalog_tables"].extend([
            {"id": t1, "workspace_id": ws_id, "file_id": f1, "name": "orders", "source_sheet": None},
            {"id": t2, "workspace_id": ws_id, "file_id": f2, "name": "customers", "source_sheet": None},
        ])
        store.tables["catalog_columns"].extend([
            {"id": "c1", "workspace_id": ws_id, "table_id": t1, "name": "customer_id", "data_type": "text"},
            {"id": "c2", "workspace_id": ws_id, "table_id": t2, "name": "customer_id", "data_type": "text"},
        ])
        h1, h2 = "1" * 64, "2" * 64
        p1 = store.upload(
            ws_id,
            h1,
            "orders.csv",
            f"customer_id\n{secret_a}_1\n{secret_a}_2\n{secret_a}_3\n".encode(),
        )
        # Malformed CSV bytes containing secret_b that trigger pandas ParserError
        p2 = store.upload(
            ws_id,
            h2,
            "customers.csv",
            f'customer_id\n"{secret_b}_unclosed_quote\n1,2,3,4\n'.encode(),
        )
        store.tables["files"].extend([
            {"id": f1, "workspace_id": ws_id, "filename": "orders.csv", "content_hash": h1, "storage_path": p1, "size_bytes": 80, "state": "READY"},
            {"id": f2, "workspace_id": ws_id, "filename": "customers.csv", "content_hash": h2, "storage_path": p2, "size_bytes": 80, "state": "READY"},
        ])

        with (
            patch("app.catalog.relationship_detection.rls_client", return_value=store.rls_for({ws_id})),
            patch("app.catalog.relationship_detection.service_client", return_value=store.service()),
            patch("app.catalog.relationship_detection.fetch_file", side_effect=store.download),
            caplog.at_level(logging.DEBUG),
        ):
            detect_and_persist_relationships(ws_id, jwt="ws-jwt")

        logged_text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert secret_a not in logged_text
        assert secret_b not in logged_text
