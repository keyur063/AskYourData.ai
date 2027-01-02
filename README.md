# AskYourData.ai

Upload a CSV, ask questions about it in plain English, get back a validated
answer with the SQL that produced it. Built as a lean, safety-first MVP —
natural language is never trusted directly against your data; every
question is compiled into a structured, validated query before anything
executes.

## What this actually does

1. Upload a CSV — schema (columns, types) is inferred automatically.
2. Ask a question in plain English (e.g. "how many students enrolled in
   2025?").
3. A Groq-hosted LLM (your own API key, not a shared platform key) plans
   the query as a structured intermediate representation — never raw SQL
   generated blindly.
4. That plan is validated: schema-checked, and explicitly blocked if it
   contains any write/delete/update/drop-style intent — read-only, always.
5. The validated plan compiles to SQL and runs against your data via DuckDB.
6. You get a plain-language answer, a result table, and the exact SQL that
   ran — full transparency, nothing hidden.

Every user brings their own Groq API key (encrypted at rest, never
returned by the API once saved). Multi-tenant workspace isolation is
enforced by PostgreSQL Row-Level Security at the database layer, not just
application code.

## Tech stack

- **Backend:** Python / FastAPI
- **Frontend:** Next.js (App Router) / TypeScript
- **Database & Auth:** Supabase (PostgreSQL + Row-Level Security + Auth)
- **Query execution:** DuckDB
- **LLM:** Groq (OpenAI-compatible API), per-user key, encrypted with Fernet

## Project structure

```text
backend/app/
├── api/                    # FastAPI routes
│   ├── workspaces.py       # workspace CRUD
│   ├── files.py            # CSV upload
│   ├── catalog.py          # schema/table inspection
│   ├── query.py            # natural language query endpoint
│   └── me.py                # per-user Groq API key management
├── core/
│   ├── config.py            # env-driven settings
│   ├── security.py          # Supabase JWT verification
│   └── supabase_client.py   # Supabase client wrapper
├── ingestion/                # CSV parsing, validation, schema inference
├── catalog/                  # schema/table metadata service
├── ir/
│   └── validator.py          # validates the LLM's query plan against a schema
├── execution/
│   ├── duckdb_backend.py     # compiles the validated plan to SQL, runs it
│   └── safety_validator.py   # rejects any write/DDL intent — the core
│                              #   safety boundary of the whole system
├── llm/
│   ├── provider_interface.py # abstract LLM provider contract
│   ├── adapters/groq_adapter.py
│   ├── key_store.py           # per-user encrypted API key storage
│   ├── planner.py             # turns a question into a structured plan
│   ├── confidence.py          # low-confidence fallback (asks to rephrase
│   │                          #   instead of guessing)
│   └── repair.py               # retries a failed query once with the error
│                                #   fed back to the LLM
└── query_pipeline/
    └── orchestrator.py         # wires the whole flow above together

frontend/app/
├── login/page.tsx
├── dashboard/page.tsx         # workspace list
├── workspace/[id]/page.tsx    # upload, schema preview, chat interface
├── settings/page.tsx          # Groq API key management
└── lib/
    ├── supabase-client.ts
    └── api-client.ts
```

## Running it locally

### 1. Prerequisites
- Python 3.11+
- Node.js
- A Supabase project (free tier is fine) with the SQL migrations in `db/`
  applied in the following order:
  1. `db/schema-lean.sql` — Lean MVP baseline schema and RLS policies
  2. `db/schema-phase2-delta.sql` — Phase 2 `relationships` table and RLS policy
  3. `db/schema-phase2-catalog-tables-source-sheet.sql` — nullable `catalog_tables.source_sheet` column for Excel worksheet tracking
  4. `db/schema-phase2-relationships-workspace-fk.sql` — workspace-scoped composite foreign keys on `relationships`
  5. `db/schema-phase2-catalog-tables-file-workspace-fk.sql` — workspace-scoped composite foreign key from `catalog_tables` to `files`
  6. `db/schema-phase2-metadata-permissions-and-workspace-fks.sql` — SH-4 SELECT-only authenticated metadata permissions / `user_api_keys` lockdown and SH-5 workspace-scoped composite FKs on `catalog_columns` and `llm_usage` (requires PostgreSQL 15+)
  7. `db/schema-phase2-query-history.sql` — persistent query history metadata columns (`confidence`, `repaired`, `truncated`, `max_returned_rows`, `result_row_count`), tightened `query_history` SELECT RLS requiring both workspace membership and `user_id = auth.uid()`, and composite chronological index `(workspace_id, user_id, created_at DESC, request_id DESC)`
- Supabase Storage bucket configuration (backend-managed via Dashboard → Storage):
  - Create a **private** bucket named `files` (`public = false`).
  - Set the bucket file size limit to **5 MiB** (`5,242,880` bytes, matching `MAX_FILE_SIZE_MB=5`).
  - Restrict allowed MIME types to `text/csv` and `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`.
  - Keep **zero** `PUBLIC`, `anon`, or `authenticated` RLS policies on `storage.objects` for the `files` bucket — all Storage reads, uploads (`upsert = false`), and compensating cleanups are mediated exclusively by the backend `service_role` client after workspace and path validation.
  - **Existing project cleanup:** if upgrading an earlier Supabase project, inspect Storage → Policies and remove any legacy `storage.objects` policy such as `"workspace members can access their files"` (`ALL` granted to `PUBLIC`) where present.
- A Groq API key from [console.groq.com](https://console.groq.com) — each
  user of the app provides their own; you'll need one for your own testing

### 2. Backend setup

```bash
cd backend
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Copy `.env.example` to `.env` and fill in:
```text
APP_ENV=development
CORS_ALLOWED_ORIGINS=
SUPABASE_URL=
SUPABASE_ANON_KEY=
SUPABASE_SERVICE_ROLE_KEY=
DATABASE_URL=
ENCRYPTION_KEY=
GROQ_BASE_URL=https://api.groq.com/openai/v1
GROQ_TIMEOUT_SECONDS=30
GROQ_MAX_RETRIES=2
GROQ_MAX_OUTPUT_TOKENS=2048

# Upload, CSV & Excel safety limits
MAX_FILE_SIZE_MB=5
UPLOAD_MULTIPART_OVERHEAD_BYTES=262144
MAX_CSV_COLUMNS=500
MAX_EXCEL_ZIP_ENTRIES=500
MAX_EXCEL_UNCOMPRESSED_BYTES=52428800
MAX_EXCEL_SHEETS=25
MAX_EXCEL_ROWS=200000
MAX_EXCEL_COLUMNS=500
MAX_EXCEL_CELLS=2000000
MAX_EXCEL_MERGED_RANGES=10000
MAX_EXCEL_MERGED_CELLS=50000

# Query pipeline & DuckDB resource limits
MAX_QUERY_REPAIR_ATTEMPTS=1
MAX_ROWS_SCANNED=1000000
QUERY_TIMEOUT_SECONDS=10
DUCKDB_MEMORY_LIMIT_MB=256
DUCKDB_THREADS=1
MAX_RETURNED_ROWS=1000
MAX_QUERY_JOINS=3

# Persistent query history storage & retrieval bounds
HISTORY_DEFAULT_LIMIT=20
HISTORY_MAX_LIMIT=50
HISTORY_MAX_STORED_ROWS=200
HISTORY_MAX_STORED_RESULT_BYTES=131072
HISTORY_MAX_RESPONSE_BYTES=3145728

# Heavy-operation concurrency
MAX_CONCURRENT_HEAVY_OPS=2
HEAVY_OP_ACQUIRE_TIMEOUT_SECONDS=15

# Single-instance in-memory rate limiting
RATE_LIMIT_ENABLED=true
RATE_LIMIT_WINDOW_SECONDS=60
RATE_LIMIT_QUERIES_PER_MINUTE=15
RATE_LIMIT_UPLOADS_PER_MINUTE=10
RATE_LIMIT_MUTATIONS_PER_MINUTE=20
RATE_LIMIT_HISTORY_READS_PER_MINUTE=60
RATE_LIMIT_AUTH_FAILURES_PER_MINUTE=30
RATE_LIMIT_MAX_BUCKETS=10000
TRUSTED_PROXY_CIDRS=
```

### Runtime limits and single-instance deployment notes

- **Excel & CSV safety:** `.xlsx` archives are validated across ingestion, query execution, and relationship detection by streaming actual decompressed bytes (not trusting ZIP headers alone) and streaming-parsing worksheet XML for dimensions, actual cell counts, and merged-cell expansion before `openpyxl` materializes cell objects. CSV inputs are bounded to `MAX_CSV_COLUMNS` (default `500`) before `pandas.read_csv`.
- **Upload limits:** File uploads are capped at `MAX_FILE_SIZE_MB` (default `5` MiB) via bounded chunked reads, and an ASGI pre-parsing body limit enforces `MAX_FILE_SIZE_MB + UPLOAD_MULTIPART_OVERHEAD_BYTES` (default `5` MiB + `256` KiB) on requests with or without `Content-Length`.
- **DuckDB execution bounds:** Every query runs in a fresh in-memory DuckDB connection configured with `memory_limit=256MB`, `threads=1`, `max_temp_directory_size=0B`, `enable_external_access=false`, extension auto-install/auto-load/community/unsigned extensions disabled, `lock_configuration=true`, a `10`s interrupt timeout (`504`), a maximum of `3` joins, and bounded result fetching (`MAX_RETURNED_ROWS=1000`, surfaced via `truncated: true` and `X-Result-Truncated: true`). Output-row truncation caps response size only and is not relied upon to prevent intermediate join explosions (which are bounded by join/row/memory/timeout limits).
- **Persistent query history:** Successful query executions only (including auto-repaired queries; excluding low-confidence fallbacks, write-intent rejections, errors, and timeouts) are persisted best-effort to `public.query_history` outside the heavy-op concurrency slot. Persistence failures are non-blocking and surface `history_saved: false` while still returning the computed answer. Each stored snapshot is capped at `HISTORY_MAX_STORED_ROWS=200` rows and `HISTORY_MAX_STORED_RESULT_BYTES=131072` (128 KiB) serialized JSONB with precision-preserving serialization; larger results retain question, SQL, columns, and metadata as a saved preview. Retrieval (`GET /workspaces/{id}/query-history`) is authenticated and RLS-enforced for both workspace membership and user ownership (`user_id = auth.uid()`), returns the most recent `HISTORY_DEFAULT_LIMIT=20` (max `HISTORY_MAX_LIMIT=50`) records fitting within the aggregate `HISTORY_MAX_RESPONSE_BYTES=3145728` (3 MiB) JSON budget via bounded batches, and requires zero LLM calls or SQL re-execution. Saved snapshots remain viewable even if source files are later deleted or the user removes their Groq API key. There is no automatic pruning or TTL deletion of older history rows.
- **Concurrency & LLM bounds:** Synchronous Supabase, Groq, pandas, openpyxl, and DuckDB operations run off the FastAPI event loop. Heavy upload and query work is bounded to `MAX_CONCURRENT_HEAVY_OPS=2` concurrent operations per process (returning `503` with `Retry-After` when saturated while `/health` remains responsive). Groq calls use `GROQ_TIMEOUT_SECONDS=30`, `GROQ_MAX_RETRIES=2`, and `GROQ_MAX_OUTPUT_TOKENS=2048`.
- **Rate limiting (single-process limitation & trusted proxies):** Rate limits (`15`/min queries, `10`/min uploads, `20`/min workspace/key mutations, `60`/min history reads per authenticated user; `30`/min pre-auth/invalid-auth attempts per client IP; `/health` exempt) are stored in bounded, thread-safe process memory (`RATE_LIMIT_MAX_BUCKETS=10000`). Counters are **not** shared across multiple worker processes or replicas and reset on restart — run a single uvicorn worker until a shared store or edge rate limiter is deployed. `X-Forwarded-For` / `X-Real-IP` headers are **ignored** by default (`TRUSTED_PROXY_CIDRS=""`); only set `TRUSTED_PROXY_CIDRS` to the exact IP/CIDR of a trusted reverse proxy that overwrites/appends `X-Forwarded-For`. Always start Uvicorn with `--no-proxy-headers` because Uvicorn enables `ProxyHeadersMiddleware` (`trusted_hosts="127.0.0.1"`) by default, which otherwise rewrites `scope["client"]` from `X-Forwarded-For` before the application's `TRUSTED_PROXY_CIDRS` check runs.

Generate `ENCRYPTION_KEY` once (used to encrypt every user's stored Groq
key — back it up somewhere safe, losing it makes stored keys
unrecoverable):
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Run it:
```bash
uvicorn app.main:app --reload --no-proxy-headers
```

Check it's alive: `curl http://localhost:8000/health`

### 3. Frontend setup

Requires Node.js `>=20.9.0 <23` (Node.js **22 LTS** recommended for production; see `frontend/.nvmrc`).

```bash
cd frontend
npm install
```

Copy `.env.local.example` to `.env.local` and fill in:
```text
NEXT_PUBLIC_SUPABASE_URL=
NEXT_PUBLIC_SUPABASE_ANON_KEY=
NEXT_PUBLIC_API_URL=http://localhost:8000
```

> **Security note:** Every `NEXT_PUBLIC_*` variable is compiled into the browser bundle. Never place `SUPABASE_SERVICE_ROLE_KEY`, `ENCRYPTION_KEY`, `DATABASE_URL`, or any Groq API key in `frontend/.env.local` or prefix them with `NEXT_PUBLIC_`. Production builds (`npm run build`) fail fast if any required `NEXT_PUBLIC_*` variable is missing (no silent `http://localhost:8000` fallback) or if a `service_role` key is detected.

Type-check and build:
```bash
npm run typecheck
npm run build
```

Run in local dev:
```bash
npm run dev
```

Visit `http://localhost:3000`.

### 4. First use

1. Sign up / log in (confirm your email first if Supabase email confirmation is enabled).
2. Go to **Settings**, add your Groq API key.
3. Create a workspace, upload a CSV or Excel (`.xlsx`) workbook.
4. Ask a question about it in the chat interface.

---

## Production packaging and deployment guide

### 1. Required production environment variables

**Backend (required in `APP_ENV=production` — startup fails fast if missing or invalid):**
- `APP_ENV` — must be set to `production` (disables `/docs`, `/redoc`, `/openapi.json`, and `/auth-test`).
- `SUPABASE_URL` — `https://<project-ref>.supabase.co` (HTTPS, non-localhost).
- `SUPABASE_ANON_KEY` — Supabase public `anon` JWT (verified distinct from `service_role`).
- `SUPABASE_SERVICE_ROLE_KEY` — Supabase `service_role` JWT (backend-only; never expose to frontend).
- `ENCRYPTION_KEY` — 32-byte URL-safe base64 Fernet key used to encrypt per-user BYOK Groq keys at rest. **Back this key up securely in a secret manager / offline vault before accepting user traffic** — losing or rotating it without a key-migration procedure makes all stored user Groq keys permanently unrecoverable.
- `CORS_ALLOWED_ORIGINS` — comma-separated list of explicit `https://` frontend origins (e.g. `https://app.yourdomain.com`). Wildcards (`*`) and `localhost` origins are rejected in production.
- *(Optional / defaulted)* `PORT` (defaults to `8000`), `GROQ_BASE_URL` (defaults to `https://api.groq.com/openai/v1`; **no shared `GROQ_API_KEY` exists — BYOK is preserved**), `TRUSTED_PROXY_CIDRS` (defaults to empty `""`), and the Session 2 resource/rate-limit settings above.

**Frontend (required at build and runtime):**
- `NEXT_PUBLIC_SUPABASE_URL` — `https://<project-ref>.supabase.co`.
- `NEXT_PUBLIC_SUPABASE_ANON_KEY` — Supabase public `anon` key only.
- `NEXT_PUBLIC_API_URL` — public HTTPS URL of the FastAPI backend (e.g. `https://api.yourdomain.com`; no silent localhost fallback in production).

### 2. Backend Docker build and run

Always build `backend/Dockerfile` from the **repository root** (`.`) so `schemas/query-ir.schema.json` and `backend/app/` (including LLM prompts and output schemas) are packaged together while `.dockerignore` excludes `.env*`, `.venv`, `.git`, caches, tests, `frontend/`, and local datasets:

```bash
# Build from repository root
docker build -f backend/Dockerfile -t askyourdata-backend:latest .

# Run in production mode (pass secrets via secret manager or runtime env, never bake into image)
docker run --rm -p 8000:8000 \
  -e APP_ENV=production \
  -e PORT=8000 \
  -e SUPABASE_URL="https://<project-ref>.supabase.co" \
  -e SUPABASE_ANON_KEY="<supabase-anon-key>" \
  -e SUPABASE_SERVICE_ROLE_KEY="<supabase-service-role-key>" \
  -e ENCRYPTION_KEY="<fernet-encryption-key>" \
  -e CORS_ALLOWED_ORIGINS="https://app.yourdomain.com" \
  askyourdata-backend:latest
```

Container runtime properties:
- Base image: `python:3.11.11-slim-bookworm`, running as unprivileged user `10001:10001` (`appuser`) with read-only application code/schemas.
- Entrypoint: `exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1 --no-proxy-headers` (no `--reload`).
- Liveness check: `GET http://localhost:8000/health` → HTTP `200` `{"status":"ok","version":"0.1.0-lean","request_id":"..."}`.

### 3. Recommended infrastructure sizing, ingress, CORS, and proxy controls

- **Initial container sizing:** Start with **1 vCPU and 2 GiB RAM** for the single-worker backend container (accommodating `DUCKDB_MEMORY_LIMIT_MB=256`, `MAX_CONCURRENT_HEAVY_OPS=2`, and transient pandas/`openpyxl` workbook memory within the 50 MiB XML cap), subject to load testing on representative workbooks.
- **Single-worker requirement:** Keep `--workers 1` on a single replica for the initial deployment because `rate_limiter` and `heavy_op_limiter` live in Python process memory (counters are not shared across multiple processes/replicas and reset on restart).
- **Ingress request-body limit:** Configure your reverse proxy / ingress body limit (e.g. `client_max_body_size`) to at least **6 MiB** so valid `5 MiB` file uploads plus multipart form framing (`5 MiB + 256 KiB = 5,505,024` bytes) reach the backend's pre-multipart ASGI guard cleanly while larger bodies are dropped at the edge.
- **CORS security:** Only `GET`, `POST`, `DELETE`, and `OPTIONS` with headers `Authorization`, `Content-Type`, `Accept`, and `X-Request-ID` are permitted (`allow_credentials=False`, since auth uses `Authorization: Bearer <jwt>`). Response headers `X-Request-ID`, `X-Result-Truncated`, `X-Relationship-Detection`, and `Retry-After` are exposed to the browser.
- **Trusted proxy boundary:** Keep `--no-proxy-headers` on Uvicorn so `TRUSTED_PROXY_CIDRS` is the sole proxy-header trust boundary. Leave `TRUSTED_PROXY_CIDRS` empty unless you have verified the exact egress proxy CIDRs of your selected hosting provider **and** confirmed that the provider overwrites or appends `X-Forwarded-For` cleanly (preventing client IP spoofing). Never use `0.0.0.0/0` or `::/0`.

### 4. Production deployment & smoke-test checklist

1. **Database & Storage (apply migrations before deploying updated backend):** Confirm all 7 SQL migrations in `db/` are applied in order (`schema-lean.sql` → `schema-phase2-delta.sql` → `schema-phase2-catalog-tables-source-sheet.sql` → `schema-phase2-relationships-workspace-fk.sql` → `schema-phase2-catalog-tables-file-workspace-fk.sql` → `schema-phase2-metadata-permissions-and-workspace-fks.sql` → `schema-phase2-query-history.sql`) — Migration #7 **must** be applied to Supabase before deploying the updated backend so the new `query_history` metadata columns and tightened ownership RLS policy are live before history writes/reads begin. Confirm the private `files` Storage bucket (5 MiB cap, CSV/XLSX MIME allowlist, zero `PUBLIC`/`anon`/`authenticated` `storage.objects` policies) is verified.
2. **Secrets & backup:** Confirm `ENCRYPTION_KEY` is backed up in your secret vault, `SUPABASE_SERVICE_ROLE_KEY` is absent from all frontend environments, and `CORS_ALLOWED_ORIGINS` matches the exact HTTPS frontend origin.
3. **Health & surface lockdown:** Verify `GET /health` returns `200`, while `GET /docs`, `GET /redoc`, `GET /openapi.json`, and `GET /auth-test` return `404`.
4. **CORS preflight:** Verify `OPTIONS /workspaces` from the allowed HTTPS frontend origin returns `200` with `Access-Control-Allow-Origin` matching that origin, and requests from an unlisted origin receive no `Access-Control-Allow-Origin` header.
5. **End-to-end user flow:** Sign in on the frontend → save BYOK Groq key in Settings → create workspace → upload a `.csv` and multi-sheet `.xlsx` → execute a single-table and multi-table join query → verify unauthenticated access to `/workspace/<id>` redirects to `/login` and an unknown workspace UUID shows "Workspace unavailable".

## Security properties (verified, not just claimed)

These were tested directly against a running instance, not assumed from
code review alone:

- **No write operations ever execute** — delete/update/drop/insert/alter
  intent is explicitly detected and blocked before the query planner even
  runs.
- **Prompt injection via data is inert** — cell values from uploaded CSVs
  are never interpolated into the LLM's instructions; only column
  names/types are. A cell containing text like "ignore previous
  instructions" is returned as plain data, never followed.
- **Cross-workspace access is blocked at the database layer** — enforced
  by PostgreSQL RLS, confirmed by replaying a real request from one user's
  session against another user's workspace ID and getting a 404, not data.
- **API keys are encrypted at rest** and never returned by any endpoint
  once saved.
