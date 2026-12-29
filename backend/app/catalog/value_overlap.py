"""
Value-overlap confirmation and confidence scoring helpers (P2.2.2).

Pure, deterministic profiling and overlap evaluation for candidate
relationships already emitted by P2.2.1 (`detect_relationships`).

Scope & semantic boundaries:
  - Strict Option B scope: evaluates ONLY column pairs proposed by P2.2.1
    name + type detection. Never performs independent cross-name discovery.
  - Overlap is a heuristic signal for candidate ranking and false-positive
    reduction; it does NOT prove foreign-key constraints, referential
    integrity, uniqueness, cardinality, or join execution safety.
  - All functions in this module are pure and side-effect-free (no database
    or storage I/O, and input DataFrames/Series are never mutated).

Sampling strategy & reliability guarantees:
  - Columns with at most `MAX_COMPLETE_COLUMN_ROWS` rows and at most
    `MAX_DISTINCT_VALUES_COMPLETE` distinct non-null values are profiled
    completely (`is_complete = True`), enabling exact overlap calculation.
  - Columns whose underlying source was prefix-truncated (e.g., historical CSV
    read capped at `nrows = MAX_COMPLETE_COLUMN_ROWS + 1`) are explicitly
    marked `is_prefix_truncated = True, is_complete = False, is_reliable = False`
    so a file prefix is never treated as representative of the full dataset
    and can never boost, down-weight, refute, or delete a candidate.
  - Full in-memory columns exceeding `MAX_COMPLETE_COLUMN_ROWS` (or exceeding
    `MAX_DISTINCT_VALUES_COMPLETE` distinct values) are profiled via
    deterministic bucketed integer-stride indexing across
    `MAX_SOURCE_SAMPLE_ROWS` rows (`is_complete = False, is_prefix_truncated = False`).
  - **Strict negative-evidence rule**: Definitive refutation (`REFUTED`) and
    down-weighting (`DOWNWEIGHTED_KEPT`) require **complete** distinct-value
    sets on BOTH sides (`profile_source.is_complete and profile_target.is_complete`).
    Sampled or incomplete evidence NEVER excludes, down-weights, or deletes a
    candidate.
  - **Bounded positive-boost rule**: A positive `+0.05` confidence boost may
    use a full-span (non-prefix-truncated) sampled referencing source ONLY
    when checked against a complete, unique referenced target (`is_complete = True`,
    zero duplicates), with sampled overlap `>= 0.80` and sufficient discrete
    distinct matches (`|I| >= 5`); any sampled overlap `< 0.80` returns
    `EvaluationStatus.INCONCLUSIVE`.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
import math
import re
from typing import Any, Hashable
from uuid import UUID

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Constants (heuristic thresholds — not statistical probabilities)
# ---------------------------------------------------------------------------

DETECTION_METHOD_NAME_SIMILARITY = "name_similarity"
DETECTION_METHOD_VALUE_OVERLAP = "value_overlap"

MIN_CONFIDENCE = 0.65
MAX_BOOSTED_CONFIDENCE = 0.990

CONFIDENCE_BOOST = 0.05
CONFIDENCE_PENALTY = 0.20

OVERLAP_REFUTE_THRESHOLD = 0.20
OVERLAP_NEUTRAL_THRESHOLD = 0.50
OVERLAP_BOOST_THRESHOLD = 0.80

# Minimum usable non-null observations and distinct values per side before
# making negative decisions (exclusion or -0.20 penalty).
MIN_USABLE_OBSERVATIONS = 3
MIN_DISTINCT_FOR_NEGATIVE = 3

# Boost gating: require meaningful distinct-value overlap so repeated
# identical values or weak low-cardinality overlaps do not earn boosts.
MIN_DISTINCT_FOR_BOOST = 5
MIN_UNIQUENESS_FOR_LOW_CARD_BOOST = 0.50
HIGH_DISTINCT_UNCONDITIONAL_BOOST = 10

# Precision & resource bounds for single-column profiling.
MAX_SAFE_FLOAT_INT = 1 << 53  # 9_007_199_254_740_992 (IEEE-754 exact integer limit)
MAX_COMPLETE_COLUMN_ROWS = 100_000
MAX_DISTINCT_VALUES_COMPLETE = 50_000
MAX_SOURCE_SAMPLE_ROWS = 10_000
MAX_VALUE_STRING_LEN = 2_048

# Canonical 36-character hyphenated UUID pattern (used only when a column's
# catalog datatype maps to the `uuid` type family).
_CANONICAL_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class NormalizationMode(str, Enum):
    """Canonical value normalization mode determined by pair type families."""

    NUMERIC = "numeric"
    TEXT = "text"
    UUID = "uuid"


class EvaluationStatus(str, Enum):
    """Outcome classification for a P2.2.1 candidate after value inspection."""

    CONFIRMED_BOOSTED = "confirmed_boosted"
    CONFIRMED_UNCHANGED = "confirmed_unchanged"
    DOWNWEIGHTED_KEPT = "downweighted_kept"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class ColumnValueProfile:
    """Immutable value summary for a single column under a normalization mode."""

    mode: NormalizationMode
    total_rows: int
    sampled_rows: int
    non_null_count: int
    distinct_values: frozenset[Hashable]
    is_complete: bool
    is_reliable: bool = True
    is_prefix_truncated: bool = False
    has_fractional_float: bool = False
    has_non_uuid_string: bool = False
    unreliable_reason: str | None = None
    incomplete_reason: str | None = None

    @property
    def distinct_count(self) -> int:
        return len(self.distinct_values)

    @property
    def uniqueness_ratio(self) -> float:
        if self.non_null_count <= 0:
            return 0.0
        return len(self.distinct_values) / self.non_null_count


@dataclass(frozen=True)
class OverlapEvaluation:
    """Detailed result of evaluating a single P2.2.1 candidate against values."""

    status: EvaluationStatus
    confidence: float | None
    detection_method: str | None
    effective_overlap: float | None = None
    intersection_count: int | None = None
    denominator_count: int | None = None
    reason: str = ""


# ---------------------------------------------------------------------------
# Normalization & deterministic column profiling
# ---------------------------------------------------------------------------

def series_has_native_uuid_objects(series: pd.Series) -> bool:
    """Return True iff `series` contains native Python `uuid.UUID` objects.

    DuckDB registers `uuid.UUID` Series as `UUID` (case-insensitive canonical
    equality against `UUID` or `VARCHAR`), whereas plain `str` Series are
    registered as `VARCHAR` (case-sensitive equality) even if catalog metadata
    labels a column `uuid`.
    """
    if len(series) == 0:
        return False
    # Fast skip for pure numeric / boolean / datetime dtypes.
    if pd.api.types.is_numeric_dtype(series.dtype) or pd.api.types.is_datetime64_any_dtype(series.dtype):
        return False
    for val in series.tolist():
        if _is_missing_scalar(val):
            continue
        return isinstance(val, UUID)
    return False


def select_normalization_mode(
    type_family_a: str | None,
    type_family_b: str | None,
    *,
    has_native_uuid: bool = False,
) -> NormalizationMode | None:
    """Select canonical value normalization mode for two compatible type families.

    For `uuid`/`text` and `uuid`/`uuid` pairs:
      - Uses `NormalizationMode.UUID` ONLY when at least one runtime Series
        contains native `uuid.UUID` objects (matching DuckDB's `UUID` equality).
      - When both runtime Series hold plain strings (`VARCHAR` in DuckDB),
        uses `NormalizationMode.TEXT` so `VARCHAR` identifiers are never
        lowercased beyond actual query execution semantics.
    """
    if type_family_a is None or type_family_b is None:
        return None
    pair = (type_family_a, type_family_b)
    if pair in (
        ("integer", "integer"),
        ("float", "float"),
        ("integer", "float"),
        ("float", "integer"),
    ):
        return NormalizationMode.NUMERIC
    if pair == ("text", "text"):
        return NormalizationMode.TEXT
    if pair in (
        ("uuid", "uuid"),
        ("uuid", "text"),
        ("text", "uuid"),
    ):
        return NormalizationMode.UUID if has_native_uuid else NormalizationMode.TEXT
    return None


def deterministic_stride_indices(total_rows: int, sample_size: int) -> list[int]:
    """Return `sample_size` deterministically spaced 0-based row indices.

    Divides `[0, total_rows)` into `sample_size` disjoint integer buckets
    `[base, next_base)` via `(i * total_rows) // sample_size` and selects
    `base + (i % (next_base - base))` within each bucket. This keeps indices
    strictly increasing, spans the full table evenly, uses zero PRNG or float
    math, and avoids periodic stride aliasing when data repeats at a fixed cycle.
    """
    if total_rows <= 0 or sample_size <= 0:
        return []
    if total_rows <= sample_size:
        return list(range(total_rows))
    indices: list[int] = []
    for i in range(sample_size):
        base = (i * total_rows) // sample_size
        next_base = ((i + 1) * total_rows) // sample_size
        bucket_width = max(1, next_base - base)
        indices.append(base + (i % bucket_width))
    return indices


def _is_missing_scalar(val: Any) -> bool:
    """Return True for None, pd.NA, pd.NaT, and float NaN without coercing ints."""
    if val is None or val is pd.NA or val is pd.NaT:
        return True
    if isinstance(val, (float, np.floating)):
        return math.isnan(float(val))
    return False


def _scan_values(
    raw_values: list[Any],
    mode: NormalizationMode,
    *,
    distinct_cap: int | None,
    max_string_len: int,
) -> tuple[int, frozenset[Hashable], bool, bool, bool, str | None, bool]:
    """Scan a list of raw Python/NumPy scalars into a canonical distinct set.

    Returns:
      `(non_null_count, distinct_values, is_reliable, has_fractional_float,
        has_non_uuid_string, unreliable_reason, hit_distinct_cap)`
    """
    non_null_count = 0
    distinct: set[Hashable] = set()
    has_fractional_float = False
    has_non_uuid_string = False

    if mode is NormalizationMode.NUMERIC:
        for val in raw_values:
            if _is_missing_scalar(val):
                continue
            # Explicitly reject booleans (in Python `isinstance(True, int)` is True).
            if isinstance(val, (bool, np.bool_)):
                return 0, frozenset(), False, False, False, "boolean_in_numeric_column", False

            if isinstance(val, (int, np.integer)):
                # Convert directly to Python arbitrary-precision int — NEVER via float.
                canon: Hashable = int(val)
            elif isinstance(val, Decimal):
                if val.is_nan():
                    continue
                if not val.is_finite():
                    return 0, frozenset(), False, False, False, "non_finite_decimal", False
                int_val = int(val)
                if val == int_val:
                    canon = int_val
                else:
                    has_fractional_float = True
                    canon = val
            elif isinstance(val, (float, np.floating)):
                fv = float(val)
                if math.isnan(fv):
                    continue
                if not math.isfinite(fv):
                    return 0, frozenset(), False, False, False, "non_finite_float", False
                if abs(fv) >= MAX_SAFE_FLOAT_INT:
                    # IEEE-754 float64 cannot distinguish consecutive integers >= 2**53.
                    return 0, frozenset(), False, False, False, "unsafe_float_precision", False
                if fv.is_integer():
                    canon = int(fv)
                else:
                    has_fractional_float = True
                    canon = fv
            else:
                return 0, frozenset(), False, False, False, "incompatible_numeric_value", False

            non_null_count += 1
            if canon not in distinct:
                if distinct_cap is not None and len(distinct) >= distinct_cap:
                    return (
                        non_null_count,
                        frozenset(),
                        True,
                        has_fractional_float,
                        False,
                        None,
                        True,
                    )
                distinct.add(canon)

        return (
            non_null_count,
            frozenset(distinct),
            True,
            has_fractional_float,
            False,
            None,
            False,
        )

    if mode is NormalizationMode.TEXT:
        for val in raw_values:
            if _is_missing_scalar(val):
                continue
            if not isinstance(val, str):
                # Do not silently coerce numbers, booleans, or dates to strings.
                return 0, frozenset(), False, False, False, "non_string_in_text_column", False
            # Exclude empty and whitespace-only strings, but preserve non-empty
            # identifiers verbatim (case, leading/trailing/internal whitespace,
            # and leading zeros) to match DuckDB VARCHAR `=` join semantics.
            if not val or not val.strip():
                continue
            if len(val) > max_string_len:
                return 0, frozenset(), False, False, False, "string_length_limit_exceeded", False

            non_null_count += 1
            if val not in distinct:
                if distinct_cap is not None and len(distinct) >= distinct_cap:
                    return non_null_count, frozenset(), True, False, False, None, True
                distinct.add(val)

        return non_null_count, frozenset(distinct), True, False, False, None, False

    if mode is NormalizationMode.UUID:
        for val in raw_values:
            if _is_missing_scalar(val):
                continue
            if isinstance(val, UUID):
                canon_uuid: Hashable = ("uuid", str(val).lower())
            elif isinstance(val, str):
                if not val or not val.strip():
                    continue
                if len(val) > max_string_len:
                    return 0, frozenset(), False, False, False, "string_length_limit_exceeded", False
                if _CANONICAL_UUID_RE.fullmatch(val):
                    canon_uuid = ("uuid", val.lower())
                else:
                    # Non-UUID string (or whitespace-padded string) in a VARCHAR
                    # column paired with a native UUID column: DuckDB raises
                    # ConversionException when casting non-UUID VARCHAR to UUID.
                    # Keep distinct from valid UUIDs so disjoint IDs evaluate to
                    # 0 overlap while mixed valid/invalid strings cannot boost.
                    has_non_uuid_string = True
                    canon_uuid = ("non_uuid", val)
            else:
                return 0, frozenset(), False, False, False, "incompatible_uuid_value", False

            non_null_count += 1
            if canon_uuid not in distinct:
                if distinct_cap is not None and len(distinct) >= distinct_cap:
                    return (
                        non_null_count,
                        frozenset(),
                        True,
                        False,
                        has_non_uuid_string,
                        None,
                        True,
                    )
                distinct.add(canon_uuid)

        return (
            non_null_count,
            frozenset(distinct),
            True,
            False,
            has_non_uuid_string,
            None,
            False,
        )

    return 0, frozenset(), False, False, False, "unsupported_normalization_mode", False


def profile_series(
    series: pd.Series,
    mode: NormalizationMode,
    *,
    known_row_overflow: bool = False,
    max_complete_rows: int = MAX_COMPLETE_COLUMN_ROWS,
    max_distinct_complete: int = MAX_DISTINCT_VALUES_COMPLETE,
    max_source_sample_rows: int = MAX_SOURCE_SAMPLE_ROWS,
    max_string_len: int = MAX_VALUE_STRING_LEN,
) -> ColumnValueProfile:
    """Build an immutable `ColumnValueProfile` without mutating `series`.

    Args:
        series: Column values to inspect.
        mode: Type-pair normalization mode.
        known_row_overflow: Set True when the caller truncated file reading
            (e.g., CSV `nrows = max_complete_rows + 1`) because the underlying
            table exceeded `max_complete_rows`. A truncated prefix is NEVER
            marked `is_complete=True` and NEVER sampled as if it spanned the
            entire dataset; it returns an explicitly prefix-truncated,
            unreliable profile so affected candidates remain inconclusive.
    """
    total_rows = len(series)

    # Prefix-truncated data cannot represent the full table (neither complete
    # nor a full-span sample). Return explicitly truncated/unreliable profile.
    if known_row_overflow:
        return ColumnValueProfile(
            mode=mode,
            total_rows=total_rows,
            sampled_rows=0,
            non_null_count=0,
            distinct_values=frozenset(),
            is_complete=False,
            is_reliable=False,
            is_prefix_truncated=True,
            unreliable_reason="prefix_truncated",
            incomplete_reason="row_cap_exceeded",
        )

    if total_rows == 0:
        return ColumnValueProfile(
            mode=mode,
            total_rows=0,
            sampled_rows=0,
            non_null_count=0,
            distinct_values=frozenset(),
            is_complete=True,
            is_reliable=True,
        )

    # 1. Attempt complete column scan when row count fits within `max_complete_rows`.
    if total_rows <= max_complete_rows:
        # `.tolist()` on pandas int64/uint64/Int64/object converts directly to
        # native Python scalars without upcasting integers through float64.
        raw_all = series.tolist()
        (
            non_null_count,
            distinct_vals,
            is_reliable,
            has_fractional,
            has_non_uuid,
            unreliable_reason,
            hit_distinct_cap,
        ) = _scan_values(
            raw_all,
            mode,
            distinct_cap=max_distinct_complete,
            max_string_len=max_string_len,
        )
        if not is_reliable:
            return ColumnValueProfile(
                mode=mode,
                total_rows=total_rows,
                sampled_rows=total_rows,
                non_null_count=0,
                distinct_values=frozenset(),
                is_complete=False,
                is_reliable=False,
                unreliable_reason=unreliable_reason,
            )
        if not hit_distinct_cap:
            return ColumnValueProfile(
                mode=mode,
                total_rows=total_rows,
                sampled_rows=total_rows,
                non_null_count=non_null_count,
                distinct_values=distinct_vals,
                is_complete=True,
                is_reliable=True,
                has_fractional_float=has_fractional,
                has_non_uuid_string=has_non_uuid,
            )
        incomplete_reason = "distinct_cap_exceeded"
    else:
        incomplete_reason = "row_cap_exceeded"

    # 2. Full-span deterministic stride sample (`is_complete = False`,
    #    `is_prefix_truncated = False`). Usable ONLY for bounded positive
    #    boost checks against a complete unique target — never for refutation.
    sample_cap = min(max_source_sample_rows, max_distinct_complete)
    indices = deterministic_stride_indices(total_rows, sample_cap)
    sampled_raw = series.iloc[indices].tolist()
    (
        non_null_count,
        distinct_vals,
        is_reliable,
        has_fractional,
        has_non_uuid,
        unreliable_reason,
        _hit_cap,
    ) = _scan_values(
        sampled_raw,
        mode,
        distinct_cap=None,
        max_string_len=max_string_len,
    )
    if not is_reliable:
        return ColumnValueProfile(
            mode=mode,
            total_rows=total_rows,
            sampled_rows=len(indices),
            non_null_count=0,
            distinct_values=frozenset(),
            is_complete=False,
            is_reliable=False,
            unreliable_reason=unreliable_reason,
            incomplete_reason=incomplete_reason,
        )

    return ColumnValueProfile(
        mode=mode,
        total_rows=total_rows,
        sampled_rows=len(indices),
        non_null_count=non_null_count,
        distinct_values=distinct_vals,
        is_complete=False,
        is_reliable=True,
        is_prefix_truncated=False,
        has_fractional_float=has_fractional,
        has_non_uuid_string=has_non_uuid,
        incomplete_reason=incomplete_reason,
    )


# ---------------------------------------------------------------------------
# Overlap calculation & confidence scoring
# ---------------------------------------------------------------------------

def count_set_intersection(
    set_a: frozenset[Hashable],
    set_b: frozenset[Hashable],
) -> int:
    """Count `|set_a & set_b|` in O(min(|A|, |B|)) with zero set allocation."""
    if not set_a or not set_b:
        return 0
    if len(set_a) <= len(set_b):
        return sum(1 for item in set_a if item in set_b)
    return sum(1 for item in set_b if item in set_a)


def _select_denominator_and_completeness(
    profile_source: ColumnValueProfile,
    profile_target: ColumnValueProfile,
    *,
    semantic_referenced_side: str | None,
) -> tuple[int, bool, str]:
    """Determine `(denominator_count, is_completeness_reliable, role_mode)`.

    `semantic_referenced_side` is:
      - `"target"` when schema/entity naming identifies `target` as the
        referenced entity/PK table (e.g., `Orders.customer_id -> Customers.id`
        or `Orders.customer_id -> Customers.customer_id`),
      - `"source"` when schema/entity naming identifies `source` as the
        referenced entity/PK table,
      - `None` when naming does not disambiguate FK/PK roles (e.g.,
        `Invoices.customer_id <-> Orders.customer_id`).

    Canonical storage direction alone is NEVER assumed to establish FK/PK roles.
    """
    source_is_unique_pk = (
        profile_source.is_complete
        and profile_source.non_null_count >= MIN_USABLE_OBSERVATIONS
        and profile_source.distinct_count == profile_source.non_null_count
    )
    target_is_unique_pk = (
        profile_target.is_complete
        and profile_target.non_null_count >= MIN_USABLE_OBSERVATIONS
        and profile_target.distinct_count == profile_target.non_null_count
    )
    source_has_duplicates = profile_source.distinct_count < profile_source.non_null_count
    target_has_duplicates = profile_target.distinct_count < profile_target.non_null_count

    # 1. Empirical uniqueness asymmetry (one complete unique PK, one with duplicates).
    if target_is_unique_pk and source_has_duplicates:
        # `target` is complete & unique; `source` (complete or stride-sampled) is FK.
        return profile_source.distinct_count, True, "directional_target_pk"

    if source_is_unique_pk and target_has_duplicates:
        # `source` is complete & unique; `target` (complete or stride-sampled) is FK.
        return profile_target.distinct_count, True, "directional_source_pk"

    # 2. Semantic entity / bare-PK qualification backed by a complete unique target.
    if semantic_referenced_side == "target" and target_is_unique_pk:
        return profile_source.distinct_count, True, "directional_semantic_target_pk"

    if semantic_referenced_side == "source" and source_is_unique_pk:
        return profile_target.distinct_count, True, "directional_semantic_source_pk"

    # 3. If semantic naming points to a target whose profile is incomplete,
    #    we cannot prove absence from the incomplete referenced column.
    if semantic_referenced_side == "target" and not profile_target.is_complete:
        return 0, False, "incomplete_referenced_target"
    if semantic_referenced_side == "source" and not profile_source.is_complete:
        return 0, False, "incomplete_referenced_source"

    # 4. Ambiguous peer relationship: require BOTH distinct-value sets complete.
    if not (profile_source.is_complete and profile_target.is_complete):
        return 0, False, "incomplete_peer_columns"

    return (
        min(profile_source.distinct_count, profile_target.distinct_count),
        True,
        "peer_min_containment",
    )


def evaluate_candidate_profiles(
    original_confidence: float,
    profile_source: ColumnValueProfile | None,
    profile_target: ColumnValueProfile | None,
    *,
    semantic_referenced_side: str | None = None,
) -> OverlapEvaluation:
    """Evaluate a P2.2.1 candidate using profiled column values.

    Heuristic rules:
      - Insufficient / unreliable / incomplete evidence:
          preserve `original_confidence` and `detection_method = 'name_similarity'`.
      - `effective_overlap < 0.20`:
          exclude (`EvaluationStatus.REFUTED`).
      - `0.20 <= effective_overlap < 0.50`:
          `original_confidence - 0.20`; exclude (`REFUTED`) if `< MIN_CONFIDENCE`,
          else persist with `detection_method = 'value_overlap'`.
      - `0.50 <= effective_overlap < 0.80`:
          preserve `original_confidence` and `detection_method = 'name_similarity'`.
      - `effective_overlap >= 0.80`:
          add `0.05` (capped at `0.990`) with `detection_method = 'value_overlap'`
          ONLY when distinct-value evidence is sufficient; otherwise suppress boost
          and preserve `original_confidence` and `detection_method = 'name_similarity'`.
    """
    base_conf = round(max(0.0, min(1.0, original_confidence)), 3)

    if profile_source is None or profile_target is None:
        return OverlapEvaluation(
            status=EvaluationStatus.INCONCLUSIVE,
            confidence=base_conf,
            detection_method=DETECTION_METHOD_NAME_SIMILARITY,
            reason="missing_column_profile",
        )

    if (
        not profile_source.is_reliable
        or not profile_target.is_reliable
        or profile_source.is_prefix_truncated
        or profile_target.is_prefix_truncated
    ):
        reason = (
            profile_source.unreliable_reason
            or profile_target.unreliable_reason
            or ("prefix_truncated" if (profile_source.is_prefix_truncated or profile_target.is_prefix_truncated) else "unreliable_column_profile")
        )
        return OverlapEvaluation(
            status=EvaluationStatus.INCONCLUSIVE,
            confidence=base_conf,
            detection_method=DETECTION_METHOD_NAME_SIMILARITY,
            reason=reason,
        )

    # Require at least 3 usable non-null observations per side.
    if (
        profile_source.non_null_count < MIN_USABLE_OBSERVATIONS
        or profile_target.non_null_count < MIN_USABLE_OBSERVATIONS
    ):
        return OverlapEvaluation(
            status=EvaluationStatus.INCONCLUSIVE,
            confidence=base_conf,
            detection_method=DETECTION_METHOD_NAME_SIMILARITY,
            reason="insufficient_usable_observations",
        )

    # Repeated occurrences of 1-2 values are not independent evidence.
    if (
        profile_source.distinct_count < MIN_DISTINCT_FOR_NEGATIVE
        or profile_target.distinct_count < MIN_DISTINCT_FOR_NEGATIVE
    ):
        return OverlapEvaluation(
            status=EvaluationStatus.INCONCLUSIVE,
            confidence=base_conf,
            detection_method=DETECTION_METHOD_NAME_SIMILARITY,
            reason="insufficient_distinct_values",
        )

    denominator, is_complete_enough, role_mode = _select_denominator_and_completeness(
        profile_source,
        profile_target,
        semantic_referenced_side=semantic_referenced_side,
    )
    if not is_complete_enough or denominator <= 0:
        return OverlapEvaluation(
            status=EvaluationStatus.INCONCLUSIVE,
            confidence=base_conf,
            detection_method=DETECTION_METHOD_NAME_SIMILARITY,
            reason=role_mode,
        )

    intersection_count = count_set_intersection(
        profile_source.distinct_values,
        profile_target.distinct_values,
    )
    effective_overlap = intersection_count / denominator
    both_complete = profile_source.is_complete and profile_target.is_complete

    # Use exact integer cross-multiplication for the 0.20, 0.50, and 0.80
    # rational boundaries so IEEE-754 float division never shifts boundary cases.
    lhs_100 = intersection_count * 100

    # Band 1: < 0.20 -> explicitly refuted ONLY with complete evidence on both sides.
    if lhs_100 < 20 * denominator:
        if not both_complete:
            return OverlapEvaluation(
                status=EvaluationStatus.INCONCLUSIVE,
                confidence=base_conf,
                detection_method=DETECTION_METHOD_NAME_SIMILARITY,
                effective_overlap=effective_overlap,
                intersection_count=intersection_count,
                denominator_count=denominator,
                reason="sampled_negative_evidence_inconclusive",
            )
        return OverlapEvaluation(
            status=EvaluationStatus.REFUTED,
            confidence=None,
            detection_method=None,
            effective_overlap=effective_overlap,
            intersection_count=intersection_count,
            denominator_count=denominator,
            reason="overlap_below_refute_threshold",
        )

    # Band 2: [0.20, 0.50) -> subtract 0.20 ONLY with complete evidence on both sides.
    if lhs_100 < 50 * denominator:
        if not both_complete:
            return OverlapEvaluation(
                status=EvaluationStatus.INCONCLUSIVE,
                confidence=base_conf,
                detection_method=DETECTION_METHOD_NAME_SIMILARITY,
                effective_overlap=effective_overlap,
                intersection_count=intersection_count,
                denominator_count=denominator,
                reason="sampled_negative_evidence_inconclusive",
            )
        penalized = round(max(0.0, base_conf - CONFIDENCE_PENALTY), 3)
        if penalized < MIN_CONFIDENCE:
            return OverlapEvaluation(
                status=EvaluationStatus.REFUTED,
                confidence=None,
                detection_method=None,
                effective_overlap=effective_overlap,
                intersection_count=intersection_count,
                denominator_count=denominator,
                reason="downweighted_below_min_confidence",
            )
        return OverlapEvaluation(
            status=EvaluationStatus.DOWNWEIGHTED_KEPT,
            confidence=penalized,
            detection_method=DETECTION_METHOD_VALUE_OVERLAP,
            effective_overlap=effective_overlap,
            intersection_count=intersection_count,
            denominator_count=denominator,
            reason="weak_overlap_downweighted",
        )

    # Band 3: [0.50, 0.80) -> preserve original confidence and name_similarity.
    if lhs_100 < 80 * denominator:
        return OverlapEvaluation(
            status=EvaluationStatus.CONFIRMED_UNCHANGED if both_complete else EvaluationStatus.INCONCLUSIVE,
            confidence=base_conf,
            detection_method=DETECTION_METHOD_NAME_SIMILARITY,
            effective_overlap=effective_overlap,
            intersection_count=intersection_count,
            denominator_count=denominator,
            reason="moderate_overlap_unchanged" if both_complete else "sampled_moderate_overlap_inconclusive",
        )

    # Band 4: >= 0.80 -> add +0.05 (capped at 0.990) subject to sufficient
    # distinct-value evidence, non-fractional discrete key values, and
    # DuckDB-compatible UUID strings.
    max_uniqueness = max(
        profile_source.uniqueness_ratio if profile_source.is_complete else 0.0,
        profile_target.uniqueness_ratio if profile_target.is_complete else 0.0,
    )
    has_fractional = (
        profile_source.has_fractional_float or profile_target.has_fractional_float
    )
    has_non_uuid = (
        profile_source.has_non_uuid_string or profile_target.has_non_uuid_string
    )
    has_strong_distinct_evidence = (
        not has_fractional
        and not has_non_uuid
        and intersection_count >= MIN_DISTINCT_FOR_BOOST
        and (
            max_uniqueness >= MIN_UNIQUENESS_FOR_LOW_CARD_BOOST
            or intersection_count >= HIGH_DISTINCT_UNCONDITIONAL_BOOST
        )
    )

    if not has_strong_distinct_evidence:
        # Preserve genuine low-cardinality / small lookup relationships without
        # granting an unearned boost.
        return OverlapEvaluation(
            status=EvaluationStatus.CONFIRMED_UNCHANGED,
            confidence=base_conf,
            detection_method=DETECTION_METHOD_NAME_SIMILARITY,
            effective_overlap=effective_overlap,
            intersection_count=intersection_count,
            denominator_count=denominator,
            reason="high_overlap_boost_suppressed_weak_evidence",
        )

    boosted = round(min(MAX_BOOSTED_CONFIDENCE, base_conf + CONFIDENCE_BOOST), 3)
    if abs(boosted - base_conf) < 1e-6:
        return OverlapEvaluation(
            status=EvaluationStatus.CONFIRMED_UNCHANGED,
            confidence=base_conf,
            detection_method=DETECTION_METHOD_NAME_SIMILARITY,
            effective_overlap=effective_overlap,
            intersection_count=intersection_count,
            denominator_count=denominator,
            reason="already_at_boost_cap",
        )

    return OverlapEvaluation(
        status=EvaluationStatus.CONFIRMED_BOOSTED,
        confidence=boosted,
        detection_method=DETECTION_METHOD_VALUE_OVERLAP,
        effective_overlap=effective_overlap,
        intersection_count=intersection_count,
        denominator_count=denominator,
        reason="high_overlap_boosted",
    )
