"""
Low-confidence fallback — L5.3 (Session 5); extended in P2.3.4 to also
respect join relationship confidence and clarification requirements.

If the planner's confidence score (or an unconfirmed join's relationship
confidence) is below the threshold, return a polite clarification message
instead of guessing and silently producing a wrong answer.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.core.logging import get_logger

logger = get_logger(__name__)

# Confidence threshold — below this, we bail out with a fallback message.
CONFIDENCE_THRESHOLD = 0.5

FALLBACK_MESSAGE = (
    "I'm not confident I understood your question correctly — "
    "could you rephrase or be more specific? "
    "Try mentioning specific column names or metrics you're interested in."
)

JOIN_CONFIDENCE_FALLBACK_MESSAGE = (
    "I'm not confident how these tables should be joined for your question — "
    "could you specify which tables and matching columns to join on?"
)


def _match_relationship(
    join: Mapping[str, Any],
    relationships: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Find the best matching relationship record (undirected) for an IR join."""
    pair_a = (join.get("left"), join.get("left_column"))
    pair_b = (join.get("right"), join.get("right_column"))
    best: Mapping[str, Any] | None = None
    best_rank: tuple[int, float] = (-1, -1.0)

    for rel in relationships:
        src_pair = (rel.get("source_table"), rel.get("source_column"))
        tgt_pair = (rel.get("target_table"), rel.get("target_column"))
        if (src_pair == pair_a and tgt_pair == pair_b) or (
            src_pair == pair_b and tgt_pair == pair_a
        ):
            confirmed = 1 if bool(rel.get("confirmed", False)) else 0
            try:
                conf = float(rel.get("confidence", 0.0))
            except (TypeError, ValueError):
                conf = 0.0
            rank = (confirmed, conf)
            if rank > best_rank:
                best_rank = rank
                best = rel
    return best


def check_confidence(
    ir: dict[str, Any],
    *,
    relationships: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Check if the planner's IR (and any joins) have sufficient confidence.

    Args:
        ir: The planner output dict (must include a ``confidence`` field).
        relationships: Optional authorized workspace relationships to verify
            join relationship confidence against authoritative DB metadata.

    Returns:
        None if confidence is sufficient (proceed with execution).
        A fallback response dict ``{"fallback": True, "message": "...", "confidence": ...}``
        if planner or join relationship confidence is too low.
    """
    confidence = ir.get("confidence", 0.0)

    if confidence < CONFIDENCE_THRESHOLD:
        logger.info(
            "Low confidence (%.2f < %.2f) — returning fallback. IR operation=%s",
            confidence, CONFIDENCE_THRESHOLD, ir.get("operation"),
        )
        return {
            "fallback": True,
            "message": FALLBACK_MESSAGE,
            "confidence": confidence,
        }

    joins = ir.get("joins") or []
    for join in joins:
        if not isinstance(join, Mapping):
            continue

        matched_rel = (
            _match_relationship(join, relationships)
            if relationships is not None
            else None
        )
        if matched_rel is not None:
            if bool(matched_rel.get("confirmed", False)):
                continue
            rel_conf = float(matched_rel.get("confidence", 0.0))
            if rel_conf < CONFIDENCE_THRESHOLD:
                logger.info(
                    "Low join relationship confidence (%.2f < %.2f) — returning fallback.",
                    rel_conf, CONFIDENCE_THRESHOLD,
                )
                return {
                    "fallback": True,
                    "message": JOIN_CONFIDENCE_FALLBACK_MESSAGE,
                    "confidence": min(float(confidence), rel_conf),
                }
        else:
            ir_rel_conf = join.get("relationship_confidence")
            if ir_rel_conf is not None and float(ir_rel_conf) < CONFIDENCE_THRESHOLD:
                logger.info(
                    "Low IR join relationship_confidence (%.2f < %.2f) — returning fallback.",
                    float(ir_rel_conf), CONFIDENCE_THRESHOLD,
                )
                return {
                    "fallback": True,
                    "message": JOIN_CONFIDENCE_FALLBACK_MESSAGE,
                    "confidence": min(float(confidence), float(ir_rel_conf)),
                }

    return None
