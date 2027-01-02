"""
Environment-driven settings for AskYourData.ai backend.

All values are read from environment variables (or .env in local dev).
Never hardcode secrets here — populate .env from .env.example and fill
real values yourself outside the agent conversation.

LLM model: each user brings their own Groq API key (BYOK) — there is NO
platform-wide GROQ_API_KEY here. GROQ_BASE_URL is the one platform-wide
Groq setting (same endpoint for every user). Per-user keys are stored
encrypted in `user_api_keys` and decrypted in memory by the Groq adapter
when making a call on that user's behalf.
"""
from __future__ import annotations

import base64
import ipaddress
import json
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings

_VALID_APP_ENVS: frozenset[str] = frozenset({"development", "production"})
_LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"})
_PLACEHOLDER_MARKERS: tuple[str, ...] = (
    "your-project",
    "your_",
    "your-",
    "changeme",
    "replace-me",
    "replace_me",
    "example.supabase.co",
    "<",
    ">",
)


def _looks_like_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def _extract_jwt_role_unverified(token: str) -> str | None:
    """Inspect a 3-part JWT payload's `role` claim without logging or exposing the token."""
    parts = token.strip().split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode((payload_b64 + padding).encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    role = obj.get("role") if isinstance(obj, dict) else None
    return role if isinstance(role, str) else None


def _validate_https_service_url(raw_url: str, *, field_name: str, reject_local: bool) -> None:
    val = raw_url.strip()
    if not val:
        raise ValueError(f"{field_name} is required in production.")
    if _looks_like_placeholder(val):
        raise ValueError(f"{field_name} contains a placeholder value.")
    parsed = urlparse(val)
    if parsed.username or parsed.password:
        raise ValueError(f"{field_name} must not embed credentials.")
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError(f"{field_name} must be a valid https:// URL.")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{field_name} must not contain query parameters or fragments.")
    if reject_local and parsed.hostname.lower() in _LOCAL_HOSTS:
        raise ValueError(f"{field_name} must not point to localhost in production.")


class Settings(BaseSettings):
    # Runtime environment ('development' or 'production')
    app_env: str = "development"

    # Explicit comma-separated allowed CORS origins (e.g. "https://app.example.com").
    # In development, empty defaults to ["http://localhost:3000"].
    # In production, at least one explicit https:// origin is required and '*' is rejected.
    cors_allowed_origins: str = ""

    # Supabase (secrets excluded from repr to prevent accidental log exposure)
    supabase_url: str = ""
    supabase_anon_key: str = Field(default="", repr=False)
    supabase_service_role_key: str = Field(default="", repr=False)
    database_url: str = Field(default="", repr=False)

    # Groq — platform-wide base URL only; no global API key (BYOK)
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_timeout_seconds: float = Field(default=30.0, ge=1.0, le=120.0)
    groq_max_retries: int = Field(default=2, ge=0, le=5)
    groq_max_output_tokens: int = Field(default=2048, ge=256, le=8192)

    # Symmetric encryption key for per-user stored Groq API keys.
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # Losing this key makes every stored user API key unrecoverable.
    encryption_key: str = Field(default="", repr=False)

    # Upload & ingestion limits (P0-4 / SH-7 / P0-5)
    max_file_size_mb: int = Field(default=5, ge=1, le=50)
    upload_multipart_overhead_bytes: int = Field(
        default=256 * 1024, ge=4096, le=4 * 1024 * 1024
    )
    max_csv_columns: int = Field(default=500, ge=1, le=10_000)
    max_excel_zip_entries: int = Field(default=500, ge=1, le=5_000)
    max_excel_uncompressed_bytes: int = Field(
        default=50 * 1024 * 1024, ge=1024 * 1024, le=500 * 1024 * 1024
    )
    max_excel_sheets: int = Field(default=25, ge=1, le=200)
    max_excel_rows: int = Field(default=200_000, ge=1, le=2_000_000)
    max_excel_columns: int = Field(default=500, ge=1, le=10_000)
    max_excel_cells: int = Field(default=2_000_000, ge=1, le=20_000_000)
    max_excel_merged_ranges: int = Field(default=10_000, ge=1, le=100_000)
    max_excel_merged_cells: int = Field(default=50_000, ge=1, le=500_000)

    # Query pipeline & DuckDB resource limits (P0-6)
    max_query_repair_attempts: int = Field(default=1, ge=0, le=3)
    max_rows_scanned: int = Field(default=1_000_000, ge=1, le=10_000_000)
    query_timeout_seconds: int = Field(default=10, ge=1, le=300)
    duckdb_memory_limit_mb: int = Field(default=256, ge=32, le=4096)
    duckdb_threads: int = Field(default=1, ge=1, le=16)
    max_returned_rows: int = Field(default=1_000, ge=1, le=100_000)
    max_query_joins: int = Field(default=3, ge=0, le=10)

    # Persistent query history storage & retrieval bounds (Step 17.5.10.2)
    history_default_limit: int = Field(default=20, ge=1, le=200)
    history_max_limit: int = Field(default=50, ge=1, le=200)
    history_max_stored_rows: int = Field(default=200, ge=1, le=10_000)
    history_max_stored_result_bytes: int = Field(
        default=131_072, ge=1024, le=10_485_760
    )
    history_max_response_bytes: int = Field(
        default=3_145_728, ge=4096, le=52_428_800
    )

    # Heavy-operation concurrency controls (P0-7)
    max_concurrent_heavy_ops: int = Field(default=2, ge=1, le=32)
    heavy_op_acquire_timeout_seconds: float = Field(default=15.0, ge=0.1, le=120.0)

    # In-memory rate limiting (P0-8; single-instance deployment)
    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    rate_limit_queries_per_minute: int = Field(default=15, ge=1, le=10_000)
    rate_limit_uploads_per_minute: int = Field(default=10, ge=1, le=10_000)
    rate_limit_mutations_per_minute: int = Field(default=20, ge=1, le=10_000)
    rate_limit_history_reads_per_minute: int = Field(default=60, ge=1, le=10_000)
    rate_limit_auth_failures_per_minute: int = Field(default=30, ge=1, le=10_000)
    rate_limit_max_buckets: int = Field(default=10_000, ge=100, le=1_000_000)
    # Comma-separated trusted reverse-proxy IPs or CIDRs (empty = never trust X-Forwarded-For)
    trusted_proxy_cidrs: str = ""

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": False,
        "hide_input_in_errors": True,
    }

    @field_validator("app_env", mode="before")
    @classmethod
    def _normalize_app_env(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("APP_ENV must be 'development' or 'production'.")
        normalized = value.strip().lower()
        if normalized not in _VALID_APP_ENVS:
            raise ValueError("APP_ENV must be 'development' or 'production'.")
        return normalized

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    def parsed_cors_origins(self) -> list[str]:
        """Return validated CORS origins for the active environment."""
        raw = self.cors_allowed_origins.strip()
        if not raw:
            if self.is_production:
                raise ValueError(
                    "CORS_ALLOWED_ORIGINS is required in production and cannot fall back to localhost."
                )
            return ["http://localhost:3000"]

        origins: list[str] = []
        seen: set[str] = set()
        for item in raw.split(","):
            token = item.strip()
            if not token:
                continue
            if "*" in token:
                raise ValueError(
                    "CORS_ALLOWED_ORIGINS must not contain wildcard ('*') origins."
                )
            parsed = urlparse(token)
            if parsed.username or parsed.password:
                raise ValueError("CORS_ALLOWED_ORIGINS entries must not embed credentials.")
            scheme = parsed.scheme.lower()
            if self.is_production and scheme != "https":
                raise ValueError(
                    "CORS_ALLOWED_ORIGINS entries in production must use https://."
                )
            if not self.is_production and scheme not in ("http", "https"):
                raise ValueError(
                    "CORS_ALLOWED_ORIGINS entries must use http:// or https://."
                )
            if not parsed.hostname or not parsed.netloc:
                raise ValueError("CORS_ALLOWED_ORIGINS contains an invalid origin URL.")
            if self.is_production and parsed.hostname.lower() in _LOCAL_HOSTS:
                raise ValueError(
                    "CORS_ALLOWED_ORIGINS in production must not allow localhost origins."
                )
            if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
                raise ValueError(
                    "CORS_ALLOWED_ORIGINS entries must be bare origins (scheme://host[:port]) with no path or query."
                )
            normalized_origin = f"{scheme}://{parsed.netloc.lower()}"
            if normalized_origin not in seen:
                seen.add(normalized_origin)
                origins.append(normalized_origin)

        if not origins:
            raise ValueError("CORS_ALLOWED_ORIGINS must specify at least one valid origin.")
        return origins

    def validate_for_runtime(self) -> None:
        """Fail fast on invalid configuration without exposing any secret values."""
        # Always validate explicit CORS origins if supplied (even in development).
        self.parsed_cors_origins()

        if self.history_default_limit > self.history_max_limit:
            raise ValueError(
                "HISTORY_DEFAULT_LIMIT must be less than or equal to HISTORY_MAX_LIMIT."
            )

        if not self.is_production:
            return

        _validate_https_service_url(
            self.supabase_url,
            field_name="SUPABASE_URL",
            reject_local=True,
        )
        _validate_https_service_url(
            self.groq_base_url,
            field_name="GROQ_BASE_URL",
            reject_local=True,
        )

        anon = self.supabase_anon_key.strip()
        if not anon or len(anon) < 20 or _looks_like_placeholder(anon):
            raise ValueError("SUPABASE_ANON_KEY is missing or invalid in production.")
        if _extract_jwt_role_unverified(anon) == "service_role":
            raise ValueError(
                "SUPABASE_ANON_KEY must not be set to a service_role credential."
            )

        svc = self.supabase_service_role_key.strip()
        if not svc or len(svc) < 20 or _looks_like_placeholder(svc):
            raise ValueError(
                "SUPABASE_SERVICE_ROLE_KEY is missing or invalid in production."
            )
        if _extract_jwt_role_unverified(svc) == "anon":
            raise ValueError(
                "SUPABASE_SERVICE_ROLE_KEY must not be set to an anon credential."
            )
        if anon == svc:
            raise ValueError(
                "SUPABASE_ANON_KEY and SUPABASE_SERVICE_ROLE_KEY must be distinct keys."
            )

        enc = self.encryption_key.strip()
        if not enc or _looks_like_placeholder(enc):
            raise ValueError("ENCRYPTION_KEY is required in production.")
        try:
            Fernet(enc.encode("utf-8"))
        except Exception as exc:
            raise ValueError(
                "ENCRYPTION_KEY is invalid; expected a valid 32-byte URL-safe base64 Fernet key."
            ) from exc

        if self.trusted_proxy_cidrs.strip():
            for raw_cidr in self.trusted_proxy_cidrs.split(","):
                token = raw_cidr.strip()
                if not token:
                    continue
                try:
                    net = ipaddress.ip_network(token, strict=False)
                except ValueError as exc:
                    raise ValueError(
                        "TRUSTED_PROXY_CIDRS contains an invalid IP or CIDR network."
                    ) from exc
                if net.prefixlen == 0:
                    raise ValueError(
                        "TRUSTED_PROXY_CIDRS must not contain wildcard /0 networks in production."
                    )

    @model_validator(mode="after")
    def _validate_settings_model(self) -> "Settings":
        self.validate_for_runtime()
        return self


# Single shared instance — import this wherever settings are needed.
settings = Settings()
