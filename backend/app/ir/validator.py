"""
IR validator — validates LLM planner output against schemas/query-ir.schema.json.

Implemented in ticket L4.1 (Session 4); updated in P2.3.1 to enable
structured multi-table joins while preserving the ``needs_clarification``
and ``raw_sql`` guards.

The schema itself (schemas/query-ir.schema.json) is never modified.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import jsonschema

from app.core.config import settings

# ---------------------------------------------------------------------------
# Schema loading (once, at import time)
# ---------------------------------------------------------------------------

def _resolve_ir_schema_path() -> Path:
    """Locate `schemas/query-ir.schema.json` across local dev and container layouts."""
    here = Path(__file__).resolve()
    candidates = (
        here.parents[3] / "schemas" / "query-ir.schema.json",  # repo root & /app/backend layout
        here.parents[2] / "schemas" / "query-ir.schema.json",  # fallback /app layout
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "Required runtime schema 'schemas/query-ir.schema.json' could not be found."
    )


_SCHEMA_PATH = _resolve_ir_schema_path()

with open(_SCHEMA_PATH, "r", encoding="utf-8") as _f:
    _IR_SCHEMA: dict[str, Any] = json.load(_f)

# Extract sub-definition schemas for per-kind validation.
# The top-level schema uses allOf + if/then with additionalProperties: false
# in each definition, which causes a known draft-07 incompatibility when
# validated monolithically (top-level props like ir_version/kind get rejected
# as "additional" by the sub-definition).  We work around this by validating
# the top-level envelope manually and then validating kind-specific content
# against the appropriate definition schema separately.
_DEFINITIONS = _IR_SCHEMA.get("definitions", {})
_VALID_KINDS = {"structured", "needs_clarification", "raw_sql"}
_KIND_TO_DEFINITION: dict[str, str] = {
    "structured": "structuredQuery",
    "needs_clarification": "clarificationRequest",
    "raw_sql": "rawSqlQuery",
}

# Top-level properties that are envelope-only (not part of any kind definition)
_ENVELOPE_KEYS = {"ir_version", "kind", "request_id"}


class IRValidationError(Exception):
    """Raised when the IR dict doesn't pass JSON Schema validation."""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _validate_joins_structure(source: str, joins: list[dict[str, Any]]) -> None:
    """Validate structural invariants on a structured query's ``joins`` array.

    JSON Schema validates field presence, types, ``join_type`` enum, and
    ``relationship_confidence`` bounds. This check additionally rejects
    semantically malformed or unsupported joins that the schema allows:
      - exceeding the configured maximum join count (`settings.max_query_joins`)
      - blank / whitespace-only table or column names
      - non-finite ``relationship_confidence`` values (NaN / Inf)
      - self-joins (``left == right``)
      - duplicate table bindings (joining a table already in the FROM/JOIN tree)
      - disconnected joins (``left`` not yet bound to ``source`` or a prior join)
    """
    max_joins = settings.max_query_joins
    if len(joins) > max_joins:
        raise IRValidationError(
            f"Query contains {len(joins)} joins, which exceeds the maximum "
            f"allowed limit of {max_joins} joins."
        )

    connected_tables: set[str] = {source}

    for idx, join in enumerate(joins):
        for field in ("left", "right", "left_column", "right_column"):
            val = join.get(field)
            if not isinstance(val, str) or not val.strip():
                raise IRValidationError(
                    f"IR join[{idx}] has blank or invalid '{field}'."
                )

        left = join["left"]
        right = join["right"]

        rel_conf = join.get("relationship_confidence")
        if rel_conf is not None and (
            isinstance(rel_conf, bool) or not math.isfinite(float(rel_conf))
        ):
            raise IRValidationError(
                f"IR join[{idx}] has non-finite 'relationship_confidence'."
            )

        if left == right:
            raise IRValidationError(
                f"IR join[{idx}] is an unsupported self-join on table '{left}'."
            )

        if left not in connected_tables:
            raise IRValidationError(
                f"IR join[{idx}] is disconnected: left table '{left}' is not "
                f"the query source '{source}' or a previously joined table."
            )

        if right in connected_tables:
            raise IRValidationError(
                f"IR join[{idx}] references duplicate right table '{right}' "
                "which is already part of the query."
            )

        connected_tables.add(right)


def validate_ir(ir_dict: dict[str, Any]) -> None:
    """Validate an IR dict against schemas/query-ir.schema.json.

    Enforces:
      - ``kind`` must be ``"structured"`` (``needs_clarification`` and
        ``raw_sql`` remain disabled).
      - JSON Schema validation against ``structuredQuery`` (including ``joins``).
      - Structural join validation (non-blank identifiers, connected join graph,
        no self-joins, no duplicate joined tables).

    Raises:
        IRValidationError: on any validation failure, with a human-readable
            message suitable for logging or returning to the caller.
    """
    # -- Basic type guard --
    if not isinstance(ir_dict, dict):
        raise IRValidationError(
            f"IR must be a JSON object (dict), got {type(ir_dict).__name__}."
        )

    # -- Stage 1: top-level envelope validation ----------------------------

    # ir_version is required and must be "1.2"
    ir_version = ir_dict.get("ir_version")
    if ir_version is None:
        raise IRValidationError("Missing required top-level property: 'ir_version'.")
    if ir_version != "1.2":
        raise IRValidationError(
            f"Unsupported ir_version '{ir_version}' — only '1.2' is supported."
        )

    # kind is required and must be one of the valid enum values
    kind = ir_dict.get("kind")
    if kind is None:
        raise IRValidationError("Missing required top-level property: 'kind'.")
    if kind not in _VALID_KINDS:
        raise IRValidationError(
            f"Invalid kind '{kind}' — must be one of: {sorted(_VALID_KINDS)}."
        )

    # -- Guard: only structured kind is supported --------------------------
    if kind != "structured":
        raise IRValidationError(
            f"Lean scope only supports kind='structured', got kind='{kind}'. "
            "needs_clarification and raw_sql are deferred to the full spec."
        )

    # -- Stage 2: kind-specific body validation ----------------------------
    # Build a dict with only the non-envelope keys so additionalProperties
    # in the definition schema works correctly.
    body = {k: v for k, v in ir_dict.items() if k not in _ENVELOPE_KEYS}

    definition_name = _KIND_TO_DEFINITION[kind]
    definition_schema = _DEFINITIONS[definition_name]

    # Build a self-contained sub-schema: copy the definitions block into
    # the kind-specific schema so that $ref pointers like
    # "#/definitions/join" resolve correctly against this sub-schema.
    self_contained = {**definition_schema, "definitions": _DEFINITIONS}
    validator = jsonschema.Draft7Validator(self_contained)

    errors = list(validator.iter_errors(body))
    if errors:
        messages = []
        for err in sorted(errors, key=lambda e: list(e.absolute_path)):
            path = ".".join(str(p) for p in err.absolute_path) or "(root)"
            messages.append(f"  [{path}] {err.message}")
        raise IRValidationError(
            "IR failed JSON Schema validation:\n" + "\n".join(messages)
        )

    # -- Stage 3: semantic / structural checks -----------------------------
    source = ir_dict.get("source")
    if not isinstance(source, str) or not source.strip():
        raise IRValidationError("IR 'source' must be a non-empty table name.")

    joins = ir_dict.get("joins")
    if joins:
        _validate_joins_structure(source, joins)
