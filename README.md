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
SUPABASE_URL=
SUPABASE_ANON_KEY=
SUPABASE_SERVICE_ROLE_KEY=
DATABASE_URL=
GROQ_BASE_URL=https://api.groq.com/openai/v1
GROQ_TIMEOUT_SECONDS=30
GROQ_MAX_RETRIES=2
GROQ_MAX_OUTPUT_TOKENS=2048
ENCRYPTION_KEY=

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

# Heavy-operation concurrency
MAX_CONCURRENT_HEAVY_OPS=2
HEAVY_OP_ACQUIRE_TIMEOUT_SECONDS=15

# Single-instance in-memory rate limiting
RATE_LIMIT_ENABLED=true
RATE_LIMIT_WINDOW_SECONDS=60
RATE_LIMIT_QUERIES_PER_MINUTE=15
RATE_LIMIT_UPLOADS_PER_MINUTE=10
RATE_LIMIT_MUTATIONS_PER_MINUTE=20
RATE_LIMIT_AUTH_FAILURES_PER_MINUTE=30
RATE_LIMIT_MAX_BUCKETS=10000
TRUSTED_PROXY_CIDRS=
```

### Runtime limits and single-instance deployment notes

- **Excel & CSV safety:** `.xlsx` archives are validated across ingestion, query execution, and relationship detection by streaming actual decompressed bytes (not trusting ZIP headers alone) and streaming-parsing worksheet XML for dimensions, actual cell counts, and merged-cell expansion before `openpyxl` materializes cell objects. CSV inputs are bounded to `MAX_CSV_COLUMNS` (default `500`) before `pandas.read_csv`.
- **Upload limits:** File uploads are capped at `MAX_FILE_SIZE_MB` (default `5` MiB) via bounded chunked reads, and an ASGI pre-parsing body limit enforces `MAX_FILE_SIZE_MB + UPLOAD_MULTIPART_OVERHEAD_BYTES` (default `5` MiB + `256` KiB) on requests with or without `Content-Length`.
- **DuckDB execution bounds:** Every query runs in a fresh in-memory DuckDB connection configured with `memory_limit=256MB`, `threads=1`, `max_temp_directory_size=0B`, `enable_external_access=false`, extension auto-install/auto-load/community/unsigned extensions disabled, `lock_configuration=true`, a `10`s interrupt timeout (`504`), a maximum of `3` joins, and bounded result fetching (`MAX_RETURNED_ROWS=1000`, surfaced via `truncated: true` and `X-Result-Truncated: true`). Output-row truncation caps response size only and is not relied upon to prevent intermediate join explosions (which are bounded by join/row/memory/timeout limits).
- **Concurrency & LLM bounds:** Synchronous Supabase, Groq, pandas, openpyxl, and DuckDB operations run off the FastAPI event loop. Heavy upload and query work is bounded to `MAX_CONCURRENT_HEAVY_OPS=2` concurrent operations per process (returning `503` with `Retry-After` when saturated while `/health` remains responsive). Groq calls use `GROQ_TIMEOUT_SECONDS=30`, `GROQ_MAX_RETRIES=2`, and `GROQ_MAX_OUTPUT_TOKENS=2048`.
- **Rate limiting (single-process limitation & trusted proxies):** Rate limits (`15`/min queries, `10`/min uploads, `20`/min workspace/key mutations per authenticated user; `30`/min pre-auth/invalid-auth attempts per client IP; `/health` exempt) are stored in bounded, thread-safe process memory (`RATE_LIMIT_MAX_BUCKETS=10000`). Counters are **not** shared across multiple worker processes or replicas and reset on restart — run a single uvicorn worker until a shared store or edge rate limiter is deployed. `X-Forwarded-For` / `X-Real-IP` headers are **ignored** by default (`TRUSTED_PROXY_CIDRS=""`); only set `TRUSTED_PROXY_CIDRS` to the exact IP/CIDR of a trusted reverse proxy that overwrites/appends `X-Forwarded-For`. Always start Uvicorn with `--no-proxy-headers` because Uvicorn enables `ProxyHeadersMiddleware` (`trusted_hosts="127.0.0.1"`) by default, which otherwise rewrites `scope["client"]` from `X-Forwarded-For` before the application's `TRUSTED_PROXY_CIDRS` check runs.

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

Run it:
```bash
npm run dev
```

Visit `http://localhost:3000`.

### 4. First use

1. Sign up / log in.
2. Go to **Settings**, add your Groq API key.
3. Create a workspace, upload a CSV.
4. Ask a question about it in the chat interface.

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
