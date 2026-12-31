"""
Session 3 Pre-Deployment Hardening regression tests:
  - P0-9: Docker packaging & dependency invariants (explicit PyYAML pin,
          shared runtime schema resolution, .dockerignore secret/dataset
          exclusions, non-root Dockerfile with PORT, --workers 1,
          --no-proxy-headers, and no --reload).
  - Production environment configuration: APP_ENV validation, fail-fast startup
    validation of SUPABASE_URL, SUPABASE_ANON_KEY, SUPABASE_SERVICE_ROLE_KEY,
    ENCRYPTION_KEY, GROQ_BASE_URL, CORS_ALLOWED_ORIGINS, and TRUSTED_PROXY_CIDRS
    without exposing secret values in errors or repr(); BYOK preservation (no
    shared Groq API key required); Session 2 defaults preserved.
  - Endpoint lockdown & CORS security: /docs, /redoc, /openapi.json, and
    /auth-test disabled in production (404) while /health stays 200 and local
    development keeps them enabled; explicit HTTPS CORS origins, wildcard
    rejection, credentialed CORS disabled, OPTIONS preflight, and exposed
    headers (X-Request-ID, X-Result-Truncated, X-Relationship-Detection,
    Retry-After).
  - Production error sanitization: unhandled unexpected exceptions and Fernet
    key decryption failures return sanitized 500 JSON with X-Request-ID and
    zero stack-trace or secret leakage.
"""
from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from app.api.query import _sanitize_error_for_client
from app.core.config import Settings
from app.core.rate_limit import rate_limiter
from app.ir.validator import _resolve_ir_schema_path
from app.llm.key_store import fetch_key_for_llm
from app.main import create_app


REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"


def _make_fake_supabase_jwt(role: str) -> str:
    """Create a synthetic unsigned JWT structure carrying a `role` payload claim."""
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    payload = (
        base64.urlsafe_b64encode(json.dumps({"role": role, "iss": "supabase"}).encode())
        .decode()
        .rstrip("=")
    )
    return f"{header}.{payload}.synthetic_signature_for_unit_tests_only"


_FAKE_ANON_JWT = _make_fake_supabase_jwt("anon")
_FAKE_SERVICE_JWT = _make_fake_supabase_jwt("service_role")
_VALID_FERNET_KEY = Fernet.generate_key().decode()


def _valid_prod_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "_env_file": None,
        "app_env": "production",
        "supabase_url": "https://abcdefghijklm.supabase.co",
        "supabase_anon_key": _FAKE_ANON_JWT,
        "supabase_service_role_key": _FAKE_SERVICE_JWT,
        "encryption_key": _VALID_FERNET_KEY,
        "cors_allowed_origins": "https://app.askyourdata.example",
    }
    base.update(overrides)
    return base


@pytest.fixture(autouse=True)
def _reset_limiter():
    rate_limiter.reset()
    yield
    rate_limiter.reset()


# =========================================================================
# 1. P0-9 — Packaging, Schema Resolution & Dockerfile Invariants
# =========================================================================

class TestPackagingAndDockerInvariants:
    """Verify packaging artifacts required for container builds."""

    def test_runtime_schemas_and_prompts_resolve(self):
        ir_schema = _resolve_ir_schema_path()
        assert ir_schema.is_file()
        assert ir_schema.name == "query-ir.schema.json"

        prompt_file = BACKEND_DIR / "app" / "llm" / "prompts" / "query_planning_v1.yaml"
        output_schema = BACKEND_DIR / "app" / "llm" / "schemas" / "query_planning_output.schema.json"
        assert prompt_file.is_file()
        assert output_schema.is_file()

    def test_pyyaml_is_explicitly_pinned_in_requirements(self):
        req_text = (BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8")
        lines = [
            ln.split("#", 1)[0].strip()
            for ln in req_text.splitlines()
            if ln.split("#", 1)[0].strip()
        ]
        pyyaml_pins = [ln for ln in lines if ln.lower().startswith("pyyaml==")]
        assert len(pyyaml_pins) == 1

    def test_dockerignore_excludes_secrets_venvs_git_tests_and_datasets(self):
        dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
        for required_pattern in (
            ".env",
            ".env.*",
            "**/.env",
            ".git",
            ".venv/",
            "backend/tests/",
            "frontend/",
            "docs/",
            "db/",
            "*.csv",
            "*.xlsx",
        ):
            assert required_pattern in dockerignore

    def test_backend_dockerfile_enforces_non_root_single_worker_no_proxy_headers_and_port(self):
        dockerfile = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
        assert "FROM python:3.11." in dockerfile
        assert "USER 10001:10001" in dockerfile
        assert "COPY --chown=root:root schemas/ /app/schemas/" in dockerfile
        assert "COPY --chown=root:root backend/app/ /app/backend/app/" in dockerfile
        assert "--host 0.0.0.0" in dockerfile
        assert "${PORT:-8000}" in dockerfile
        assert "--workers 1" in dockerfile
        assert "--no-proxy-headers" in dockerfile
        assert "--reload" not in dockerfile
        assert ".env" not in dockerfile


# =========================================================================
# 2. Production Environment Configuration & Secret Protection
# =========================================================================

class TestProductionSettingsValidation:
    """Fail-fast validation in production without exposing secret values."""

    def test_valid_production_config_succeeds_without_shared_groq_key_and_hides_secrets_in_repr(self):
        s = Settings(**_valid_prod_kwargs())
        assert s.is_production is True
        assert s.parsed_cors_origins() == ["https://app.askyourdata.example"]
        # Session 2 defaults preserved
        assert s.max_file_size_mb == 5
        assert s.duckdb_memory_limit_mb == 256
        assert s.duckdb_threads == 1
        assert s.max_returned_rows == 1_000
        assert s.max_query_joins == 3
        assert s.max_concurrent_heavy_ops == 2
        assert s.rate_limit_queries_per_minute == 15
        assert s.trusted_proxy_cidrs == ""

        # repr(s) must NEVER print secret values
        rendered = repr(s)
        assert _FAKE_ANON_JWT not in rendered
        assert _FAKE_SERVICE_JWT not in rendered
        assert _VALID_FERNET_KEY not in rendered

    @pytest.mark.parametrize("bad_env", ["prod", "staging", "local", ""])
    def test_unknown_app_env_rejected(self, bad_env: str):
        with pytest.raises(ValidationError, match="APP_ENV"):
            Settings(_env_file=None, app_env=bad_env)

    @pytest.mark.parametrize(
        "override,expected_field",
        [
            ({"supabase_url": ""}, "SUPABASE_URL"),
            ({"supabase_url": "http://abcdefghijklm.supabase.co"}, "SUPABASE_URL"),
            ({"supabase_url": "https://localhost:54321"}, "SUPABASE_URL"),
            ({"supabase_url": "https://your-project.supabase.co"}, "SUPABASE_URL"),
            ({"supabase_url": "https://user:secretpass@abcdefghijklm.supabase.co"}, "SUPABASE_URL"),
            ({"supabase_anon_key": ""}, "SUPABASE_ANON_KEY"),
            ({"supabase_anon_key": "short"}, "SUPABASE_ANON_KEY"),
            ({"supabase_anon_key": _FAKE_SERVICE_JWT}, "SUPABASE_ANON_KEY"),
            ({"supabase_service_role_key": ""}, "SUPABASE_SERVICE_ROLE_KEY"),
            ({"supabase_service_role_key": _FAKE_ANON_JWT}, "SUPABASE_SERVICE_ROLE_KEY"),
            (
                {
                    "supabase_anon_key": "opaque_shared_credential_value_12345",
                    "supabase_service_role_key": "opaque_shared_credential_value_12345",
                },
                "distinct",
            ),
            ({"encryption_key": ""}, "ENCRYPTION_KEY"),
            ({"encryption_key": "short_bad_key"}, "ENCRYPTION_KEY"),
            ({"encryption_key": "not-a-valid-fernet-key-secret-value"}, "ENCRYPTION_KEY"),
            ({"groq_base_url": "http://api.groq.com/openai/v1"}, "GROQ_BASE_URL"),
            ({"cors_allowed_origins": ""}, "CORS_ALLOWED_ORIGINS"),
            ({"cors_allowed_origins": "*"}, "CORS_ALLOWED_ORIGINS"),
            ({"cors_allowed_origins": "https://*.example.com"}, "CORS_ALLOWED_ORIGINS"),
            ({"cors_allowed_origins": "http://app.example.com"}, "CORS_ALLOWED_ORIGINS"),
            ({"cors_allowed_origins": "https://localhost:3000"}, "CORS_ALLOWED_ORIGINS"),
            ({"cors_allowed_origins": "https://app.example.com/subpath"}, "CORS_ALLOWED_ORIGINS"),
            ({"trusted_proxy_cidrs": "not-a-cidr"}, "TRUSTED_PROXY_CIDRS"),
            ({"trusted_proxy_cidrs": "0.0.0.0/0"}, "TRUSTED_PROXY_CIDRS"),
            ({"trusted_proxy_cidrs": "::/0"}, "TRUSTED_PROXY_CIDRS"),
        ],
    )
    def test_invalid_production_settings_fail_fast_without_leaking_secret_values(
        self, override: dict[str, Any], expected_field: str
    ):
        sensitive_canary = "not-a-valid-fernet-key-secret-value"
        with pytest.raises(ValidationError) as exc_info:
            Settings(**_valid_prod_kwargs(**override))
        err_text = str(exc_info.value)
        assert expected_field in err_text
        # Never echo secret values or raw input_value dicts in validation error text
        assert "input_value=" not in err_text
        assert "short_bad_key" not in err_text
        assert sensitive_canary not in err_text
        assert "secretpass" not in err_text
        assert "opaque_shared_credential_value_12345" not in err_text

    def test_development_defaults_preserved_and_wildcard_cors_still_rejected(self):
        dev = Settings(_env_file=None)
        assert dev.is_production is False
        assert dev.parsed_cors_origins() == ["http://localhost:3000"]

        with pytest.raises(ValidationError, match="wildcard"):
            Settings(_env_file=None, cors_allowed_origins="*")


# =========================================================================
# 3. Production Endpoint Lockdown & CORS Security
# =========================================================================

class TestProductionEndpointsAndCORS:
    """Verify docs/auth-test lockdown and strict CORS behavior in production."""

    def test_production_disables_docs_redoc_openapi_and_auth_test_while_preserving_health(self):
        prod_settings = Settings(**_valid_prod_kwargs())
        prod_app = create_app(prod_settings)

        with TestClient(prod_app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"
            assert "X-Request-ID" in health.headers

            for disabled_path in ("/docs", "/redoc", "/openapi.json", "/auth-test"):
                resp = client.get(disabled_path)
                assert resp.status_code == 404, f"Expected 404 for {disabled_path} in production"

    def test_development_keeps_docs_openapi_and_auth_test_available(self):
        dev_app = create_app(Settings(_env_file=None, app_env="development"))
        with TestClient(dev_app) as client:
            assert client.get("/docs").status_code == 200
            assert client.get("/openapi.json").status_code == 200
            # /auth-test is mounted (returns 401 without Bearer token, not 404)
            assert client.get("/auth-test").status_code == 401

    def test_production_cors_allows_configured_origin_and_blocks_unlisted_origins(self):
        prod_settings = Settings(
            **_valid_prod_kwargs(
                cors_allowed_origins="https://app.askyourdata.example, https://staging.askyourdata.example/"
            )
        )
        prod_app = create_app(prod_settings)

        with TestClient(prod_app) as client:
            # 1. Valid OPTIONS preflight from allowed HTTPS origin with Authorization
            preflight = client.options(
                "/workspaces",
                headers={
                    "Origin": "https://app.askyourdata.example",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "Authorization, Content-Type",
                },
            )
            assert preflight.status_code == 200
            assert (
                preflight.headers.get("access-control-allow-origin")
                == "https://app.askyourdata.example"
            )
            # Credentialed CORS is intentionally NOT enabled (Bearer token auth)
            assert preflight.headers.get("access-control-allow-credentials") is None
            allow_headers = preflight.headers.get("access-control-allow-headers", "").lower()
            assert "authorization" in allow_headers
            assert "content-type" in allow_headers

            # 2. Actual GET request exposes X-Request-ID and X-Result-Truncated
            actual = client.get(
                "/health",
                headers={"Origin": "https://staging.askyourdata.example"},
            )
            assert actual.status_code == 200
            assert (
                actual.headers.get("access-control-allow-origin")
                == "https://staging.askyourdata.example"
            )
            exposed = actual.headers.get("access-control-expose-headers", "").lower()
            assert "x-request-id" in exposed
            assert "x-result-truncated" in exposed

            # 3. Disallowed origins (evil domain & localhost) receive no CORS allow header
            for disallowed in ("https://evil.example.com", "http://localhost:3000"):
                blocked_pre = client.options(
                    "/workspaces",
                    headers={
                        "Origin": disallowed,
                        "Access-Control-Request-Method": "GET",
                    },
                )
                assert blocked_pre.headers.get("access-control-allow-origin") is None

                blocked_get = client.get("/health", headers={"Origin": disallowed})
                assert blocked_get.headers.get("access-control-allow-origin") is None


# =========================================================================
# 4. Production Error Sanitization
# =========================================================================

class TestProductionErrorSanitization:
    """Unexpected server exceptions never leak stack traces or credentials."""

    def test_unhandled_exception_returns_sanitized_500_with_request_id(self, caplog):
        prod_app = create_app(Settings(**_valid_prod_kwargs()))

        @prod_app.get("/_boom_test")
        def _boom():
            raise RuntimeError(
                "FATAL DB crash postgresql://admin:super_secret_pw@db.internal:5432/prod"
            )

        with (
            TestClient(prod_app, raise_server_exceptions=False) as client,
            caplog.at_level(logging.DEBUG),
        ):
            resp = client.get("/_boom_test")

        assert resp.status_code == 500
        body = resp.json()
        assert body["detail"] == "Internal server error."
        assert body["request_id"] == resp.headers["X-Request-ID"]
        assert "super_secret_pw" not in resp.text
        assert "postgresql://" not in resp.text
        assert "Traceback" not in resp.text

        logs = "\n".join(r.getMessage() for r in caplog.records)
        assert "super_secret_pw" not in logs

    def test_key_store_decryption_failure_returns_sanitized_500_without_leaking_ciphertext(
        self, caplog
    ):
        # Encrypt with one Fernet key, then attempt decryption under a rotated key
        old_fernet = Fernet(Fernet.generate_key())
        ciphertext_hex = old_fernet.encrypt(b"gsk_live_user_secret_99999").hex()

        mock_svc = MagicMock()
        (
            mock_svc.table.return_value
            .select.return_value
            .eq.return_value
            .maybe_single.return_value
            .execute.return_value
        ).data = {
            "groq_api_key_encrypted": ciphertext_hex,
            "groq_model": None,
        }

        with (
            patch("app.llm.key_store.service_client", return_value=mock_svc),
            caplog.at_level(logging.DEBUG),
        ):
            with pytest.raises(HTTPException) as exc_info:
                fetch_key_for_llm(str(uuid4()))

        assert exc_info.value.status_code == 500
        assert "could not be decrypted" in exc_info.value.detail.lower()
        assert ciphertext_hex[:16] not in exc_info.value.detail
        logs = "\n".join(r.getMessage() for r in caplog.records)
        assert ciphertext_hex[:16] not in logs
        assert "gsk_live_user_secret_99999" not in logs

    def test_client_error_sanitizer_redacts_tokens_and_connection_urls(self):
        msg = (
            "Error with key gsk_ABCDEFGHIJKLMNOPQRST and "
            "postgresql://postgres:topsecret@db.example.com:5432/postgres "
            "at /app/backend/app/main.py"
        )
        sanitized = _sanitize_error_for_client(msg)
        assert "gsk_ABCDEFGHIJKLMNOPQRST" not in sanitized
        assert "topsecret" not in sanitized
        assert "/app/backend" not in sanitized
        assert "[redacted-secret]" in sanitized
        assert "[redacted-path]" in sanitized
