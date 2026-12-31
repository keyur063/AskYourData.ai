# syntax=docker/dockerfile:1
# Build from the repository root so shared runtime schemas are included:
#   docker build -f backend/Dockerfile -t askyourdata-backend .

FROM python:3.11.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    APP_ENV=production \
    PORT=8000

# Create an unprivileged runtime user/group (no login shell, no home dir)
RUN groupadd --system --gid 10001 appgroup \
    && useradd --system --uid 10001 --gid appgroup --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin appuser

WORKDIR /app/backend

# Install pinned Python dependencies first for layer caching
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

# Copy shared Query IR schema and backend application package (includes LLM prompts & schemas).
# Owned by root:root with read/execute permissions so the non-root runtime user
# can read code/schemas without being able to mutate application files at runtime.
COPY --chown=root:root schemas/ /app/schemas/
COPY --chown=root:root backend/app/ /app/backend/app/
RUN chmod -R a+rX /app/schemas /app/backend/app

USER 10001:10001

EXPOSE 8000

# Single worker (required for process-local rate limiting & concurrency caps),
# bind 0.0.0.0:$PORT (default 8000), disable Uvicorn proxy-header rewriting so
# TRUSTED_PROXY_CIDRS is the single proxy trust boundary, and never enable reload.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --workers 1 --no-proxy-headers"]
