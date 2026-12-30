"""
Groq adapter for AskYourData.ai.

Implemented in ticket L5.1 (Session 5).

This is the ONLY place in the codebase that imports or calls the openai SDK
(pointed at Groq's base URL — Groq's API is OpenAI-schema-compatible).
All other modules must go through app.llm.provider_interface.LLMProvider.

BYOK: the adapter takes a user_id, calls key_store.fetch_key_for_llm() to
get that user's decrypted Groq API key, and uses it for the API call. There
is no platform-wide GROQ_API_KEY. If the user has no key configured, the
adapter raises a clear HTTP 402 / user-facing error (not a generic failure).
"""
from __future__ import annotations

import json
from typing import Any

import jsonschema
from openai import OpenAI, APIConnectionError, APIStatusError, APITimeoutError

from app.core.config import settings
from app.core.logging import get_logger
from app.llm.key_store import fetch_key_for_llm
from app.llm.provider_interface import (
    LLMProvider,
    LLMProviderError,
    LLMValidationError,
)

logger = get_logger(__name__)

# Default model — can be overridden per-user via the groq_model column.
_DEFAULT_MODEL = "openai/gpt-oss-120b"


class GroqAdapter(LLMProvider):
    """OpenAI-compatible adapter for Groq's API.

    Instantiate once per request; it lazily fetches the user's key on
    the first generate() call.
    """

    def generate(
        self,
        user_id: str,
        purpose: str,
        messages: list[dict[str, str]],
        output_schema: dict[str, Any] | None = None,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Call Groq and return a validated dict.

        Raises:
            HTTPException(402): if the user has no API key configured.
            LLMValidationError: if the model output doesn't match output_schema.
            LLMProviderError: for network/API-level failures.
        """
        # --- Fetch user's key (raises HTTP 402 if absent) ----------------
        api_key, model_override = fetch_key_for_llm(user_id)
        model = model_override or _DEFAULT_MODEL

        # --- Build OpenAI client pointed at Groq (bounded timeout/retries) -
        client = OpenAI(
            api_key=api_key,
            base_url=settings.groq_base_url,
            timeout=settings.groq_timeout_seconds,
            max_retries=settings.groq_max_retries,
        )

        # --- Build request kwargs ----------------------------------------
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0,  # deterministic for structured output
            "max_tokens": settings.groq_max_output_tokens,
        }
        if output_schema is not None:
            kwargs["response_format"] = {"type": "json_object"}

        # --- Call Groq API ------------------------------------------------
        try:
            completion = client.chat.completions.create(**kwargs)
        except APITimeoutError as exc:
            logger.error(
                "Groq request timed out user=%s purpose=%s timeout=%ss",
                user_id, purpose, settings.groq_timeout_seconds,
            )
            raise LLMProviderError(
                "LLM provider request timed out. Please try again."
            ) from exc
        except APIConnectionError as exc:
            logger.error(
                "Groq connection error user=%s purpose=%s err_type=%s",
                user_id, purpose, type(exc).__name__,
            )
            raise LLMProviderError(
                "Could not connect to Groq API. Please try again."
            ) from exc
        except APIStatusError as exc:
            logger.error(
                "Groq API error user=%s purpose=%s status=%s",
                user_id, purpose, exc.status_code,
            )
            if exc.status_code == 401:
                raise LLMProviderError(
                    "Groq API key was rejected by the provider. Please check your key in Settings."
                ) from exc
            if exc.status_code == 429:
                raise LLMProviderError(
                    "Groq API rate limit reached. Please retry shortly."
                ) from exc
            raise LLMProviderError(
                f"Groq API returned HTTP status {exc.status_code}."
            ) from exc
        finally:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()

        # --- Extract response --------------------------------------------
        if not getattr(completion, "choices", None):
            raise LLMValidationError("Groq returned an empty response.")
        choice = completion.choices[0]
        raw_text = choice.message.content or ""
        finish_reason = getattr(choice, "finish_reason", None)

        # --- Log usage ---------------------------------------------------
        usage = completion.usage
        input_tokens = usage.prompt_tokens if usage else 0
        output_tokens = usage.completion_tokens if usage else 0

        logger.info(
            "LLM call: purpose=%s model=%s user=%s "
            "input_tokens=%d output_tokens=%d finish_reason=%s",
            purpose, model, user_id,
            input_tokens, output_tokens, finish_reason,
        )

        # Log to llm_usage table (best-effort — don't fail the request).
        # workspace_id is NOT NULL in llm_usage, so skip DB write only when
        # called without a workspace context (e.g. offline/standalone tests).
        if workspace_id:
            try:
                _log_usage(
                    workspace_id=workspace_id,
                    user_id=user_id,
                    provider="groq",
                    model=model,
                    purpose=purpose,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to log llm_usage user=%s purpose=%s err_type=%s",
                    user_id, purpose, type(exc).__name__,
                )
        else:
            logger.debug(
                "Skipping llm_usage DB insert because workspace_id was not provided (purpose=%s user=%s)",
                purpose, user_id,
            )

        # --- Parse and validate ------------------------------------------
        if output_schema is None:
            return {"text": raw_text}

        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            if finish_reason == "length":
                raise LLMValidationError(
                    "Groq returned non-JSON response (output token limit reached)."
                ) from exc
            raise LLMValidationError(
                "Groq returned non-JSON response."
            ) from exc

        try:
            jsonschema.validate(parsed, output_schema)
        except jsonschema.ValidationError as exc:
            raise LLMValidationError(
                f"Groq response failed schema validation: {exc.message}"
            ) from exc

        return parsed


def _log_usage(
    workspace_id: str,
    user_id: str,
    provider: str,
    model: str,
    purpose: str,
    input_tokens: int,
    output_tokens: int,
) -> None:
    """Insert a row into the llm_usage table (best-effort)."""
    from app.core.supabase_client import service_client

    service_client().table("llm_usage").insert({
        "workspace_id": workspace_id,
        "user_id": user_id,
        "provider": provider,
        "model": model,
        "purpose": purpose,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }).execute()


