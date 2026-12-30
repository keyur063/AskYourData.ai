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
from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Supabase
    supabase_url: str = ""
    supabase_anon_key: str = ""
    supabase_service_role_key: str = ""
    database_url: str = ""

    # Groq — platform-wide base URL only; no global API key (BYOK)
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_timeout_seconds: float = Field(default=30.0, ge=1.0, le=120.0)
    groq_max_retries: int = Field(default=2, ge=0, le=5)
    groq_max_output_tokens: int = Field(default=2048, ge=256, le=8192)

    # Symmetric encryption key for per-user stored Groq API keys.
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # Losing this key makes every stored user API key unrecoverable.
    encryption_key: str = ""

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

    # Heavy-operation concurrency controls (P0-7)
    max_concurrent_heavy_ops: int = Field(default=2, ge=1, le=32)
    heavy_op_acquire_timeout_seconds: float = Field(default=15.0, ge=0.1, le=120.0)

    # In-memory rate limiting (P0-8; single-instance deployment)
    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    rate_limit_queries_per_minute: int = Field(default=15, ge=1, le=10_000)
    rate_limit_uploads_per_minute: int = Field(default=10, ge=1, le=10_000)
    rate_limit_mutations_per_minute: int = Field(default=20, ge=1, le=10_000)
    rate_limit_auth_failures_per_minute: int = Field(default=30, ge=1, le=10_000)
    rate_limit_max_buckets: int = Field(default=10_000, ge=100, le=1_000_000)
    # Comma-separated trusted reverse-proxy IPs or CIDRs (empty = never trust X-Forwarded-For)
    trusted_proxy_cidrs: str = ""

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": False,
    }


# Single shared instance — import this wherever settings are needed.
settings = Settings()
