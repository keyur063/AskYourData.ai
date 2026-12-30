"""
Query planner — translates natural-language questions into Query IR.

Implemented in ticket L5.2 (Session 5); extended in P2.3.4 to pass relevant
workspace catalog and relationship metadata for multi-table join planning
without additional LLM calls.

Uses the Groq adapter (L5.1) with the system prompt from
prompts/query_planning_v1.yaml and validates the output against
schemas/query_planning_output.schema.json.

The planner is a thin orchestration layer:
  1. Load prompt template and output schema.
  2. Format the user message with table metadata (and multi-table workspace
     context + relationships when multiple tables exist).
  3. Call LLM via GroqAdapter.generate() with JSON mode + schema validation.
  4. Return the validated IR dict (or raise on failure).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
from typing import Any

import yaml

from app.core.logging import get_logger
from app.llm.adapters.groq_adapter import GroqAdapter
from app.llm.confidence import CONFIDENCE_THRESHOLD

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Load prompt template and output schema at import time.
# ---------------------------------------------------------------------------

_PROMPTS_DIR = Path(__file__).parent / "prompts"
_SCHEMAS_DIR = Path(__file__).parent / "schemas"

with open(_PROMPTS_DIR / "query_planning_v1.yaml", "r", encoding="utf-8") as _f:
    _PROMPT_TEMPLATE = yaml.safe_load(_f)

with open(_SCHEMAS_DIR / "query_planning_output.schema.json", "r", encoding="utf-8") as _f:
    _OUTPUT_SCHEMA: dict[str, Any] = json.load(_f)


# ---------------------------------------------------------------------------
# Multi-table context formatting (deterministic, zero extra LLM calls)
# ---------------------------------------------------------------------------

def _format_columns_for_table(table: Mapping[str, Any]) -> str:
    cols = table.get("columns") or []
    parts: list[str] = []
    for col in cols:
        if isinstance(col, Mapping):
            name = col.get("name")
            dtype = col.get("data_type", "text")
            if name:
                parts.append(f"{name} ({dtype})")
    return ", ".join(parts) if parts else "(no columns)"


def format_multi_table_context(
    primary_table_name: str,
    related_tables: Sequence[Mapping[str, Any]] | None,
    relationships: Sequence[Mapping[str, Any]] | None,
) -> tuple[str, str]:
    """Deterministically format related workspace tables and relationships.

    Returns ``(related_tables_description, relationships_description)``.
    Annotates low-confidence unconfirmed relationships and ambiguous table
    pairs (multiple relationships between the same pair of tables) so the
    planner respects confidence and clarification requirements.
    """
    other_tables: list[Mapping[str, Any]] = []
    known_table_names: set[str] = {primary_table_name}

    for tbl in related_tables or []:
        if not isinstance(tbl, Mapping):
            continue
        tname = tbl.get("name")
        if not isinstance(tname, str) or not tname.strip():
            continue
        known_table_names.add(tname)
        if tname != primary_table_name:
            other_tables.append(tbl)

    if other_tables:
        table_lines = [
            f"- {tbl['name']}: {_format_columns_for_table(tbl)}"
            for tbl in sorted(other_tables, key=lambda t: str(t["name"]))
        ]
        related_tables_desc = "\n".join(table_lines)
    else:
        related_tables_desc = "(none)"

    # Filter relationships strictly to tables present in this workspace context
    valid_rels: list[Mapping[str, Any]] = []
    pair_counts: dict[frozenset[str], int] = {}
    for rel in relationships or []:
        if not isinstance(rel, Mapping):
            continue
        src = rel.get("source_table")
        tgt = rel.get("target_table")
        src_col = rel.get("source_column")
        tgt_col = rel.get("target_column")
        if not (
            isinstance(src, str)
            and isinstance(tgt, str)
            and isinstance(src_col, str)
            and isinstance(tgt_col, str)
            and src in known_table_names
            and tgt in known_table_names
            and src != tgt
        ):
            continue
        valid_rels.append(rel)
        pair_key = frozenset({src, tgt})
        pair_counts[pair_key] = pair_counts.get(pair_key, 0) + 1

    if not valid_rels:
        relationships_desc = "(none detected)"
    else:
        rel_lines: list[str] = []
        sorted_rels = sorted(
            valid_rels,
            key=lambda r: (
                -int(bool(r.get("confirmed", False))),
                -float(r.get("confidence", 0.0)),
                str(r.get("source_table", "")),
                str(r.get("source_column", "")),
                str(r.get("target_table", "")),
                str(r.get("target_column", "")),
            ),
        )
        for rel in sorted_rels:
            src = rel["source_table"]
            src_col = rel["source_column"]
            tgt = rel["target_table"]
            tgt_col = rel["target_column"]
            conf = float(rel.get("confidence", 0.0))
            confirmed = bool(rel.get("confirmed", False))
            method = str(rel.get("detection_method", "name_similarity"))
            status_label = "confirmed" if confirmed else "unconfirmed"
            notes: list[str] = []
            if not confirmed and conf < CONFIDENCE_THRESHOLD:
                notes.append(
                    "LOW CONFIDENCE — do not join without clarification; set confidence < 0.5"
                )
            if pair_counts.get(frozenset({src, tgt}), 0) > 1:
                notes.append("AMBIGUOUS PAIR — multiple relationships exist between these tables")
            note_suffix = f" [{' | '.join(notes)}]" if notes else ""
            rel_lines.append(
                f"- {src}.{src_col} <-> {tgt}.{tgt_col} "
                f"(confidence: {conf:.2f}, method: {method}, status: {status_label})"
                f"{note_suffix}"
            )

        ambiguous_pairs = sorted(
            tuple(sorted(pair))
            for pair, count in pair_counts.items()
            if count > 1
        )
        for table_a, table_b in ambiguous_pairs:
            rel_lines.append(
                f"Note: Multiple relationships exist between '{table_a}' and '{table_b}'. "
                "Unless the user's question clearly specifies which column/relationship "
                "to use, set confidence below 0.5 to ask for clarification."
            )
        relationships_desc = "\n".join(rel_lines)

    return related_tables_desc, relationships_desc


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def plan_query(
    user_id: str,
    question: str,
    table_name: str,
    columns_description: str,
    *,
    workspace_id: str | None = None,
    related_tables: Sequence[Mapping[str, Any]] | None = None,
    relationships: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Translate a natural-language question into a Query IR dict.

    Args:
        user_id: UUID of the calling user (for BYOK key lookup).
        question: The user's natural-language question.
        table_name: The primary logical table name (from the catalog).
        columns_description: A human-readable description of the primary
            table's columns and their types.
        related_tables: Optional list of other authorized workspace tables
            (each with ``name`` and ``columns``) for multi-table planning.
        relationships: Optional list of authorized workspace relationships
            (each with ``source_table``, ``source_column``, ``target_table``,
            ``target_column``, ``confidence``, ``confirmed``,
            ``detection_method``).

    Returns:
        A validated IR dict matching query_planning_output.schema.json,
        including a ``confidence`` score.

    Raises:
        HTTPException(402): if the user has no API key configured.
        LLMValidationError: if the LLM output doesn't match the schema.
        LLMProviderError: on Groq API failures.
    """
    # --- Build messages ---------------------------------------------------
    system_prompt = _PROMPT_TEMPLATE["system"]

    has_other_tables = any(
        isinstance(t, Mapping)
        and isinstance(t.get("name"), str)
        and t["name"].strip()
        and t["name"] != table_name
        for t in (related_tables or [])
    )

    if has_other_tables:
        related_tables_desc, relationships_desc = format_multi_table_context(
            table_name, related_tables, relationships
        )
        user_message = _PROMPT_TEMPLATE["user_multi_table"].format(
            table_name=table_name,
            columns_description=columns_description,
            related_tables_description=related_tables_desc,
            relationships_description=relationships_desc,
            question=question,
        )
    else:
        user_message = _PROMPT_TEMPLATE["user"].format(
            table_name=table_name,
            columns_description=columns_description,
            question=question,
        )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]

    # --- Call LLM (single call, BYOK via existing GroqAdapter) ------------
    adapter = GroqAdapter()
    ir = adapter.generate(
        user_id=user_id,
        purpose="query_planning",
        messages=messages,
        output_schema=_OUTPUT_SCHEMA,
        workspace_id=workspace_id,
    )

    logger.info(
        "Planner produced IR: operation=%s source=%s joins=%d confidence=%.2f user=%s",
        ir.get("operation"),
        ir.get("source"),
        len(ir.get("joins") or []),
        ir.get("confidence", 0),
        user_id,
    )

    return ir
