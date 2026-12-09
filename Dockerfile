# syntax=docker/dockerfile:1
# Both stages use the same Python ABI and filesystem layout.
FROM docker.io/library/python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS builder

ARG POETRY_VERSION=2.5.1
ARG ALLOW_UNLOCKED=0
ENV PIP_NO_CACHE_DIR=1 \
    POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=true \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install "poetry==${POETRY_VERSION}"

# The allowlisted .dockerignore excludes credentials, caches and data.
COPY . .
RUN if [ -f poetry.lock ]; then \
        poetry check --lock; \
    elif [ "${ALLOW_UNLOCKED}" = "1" ]; then \
        echo "DEVELOPMENT ONLY: resolving unlocked dependencies"; \
        poetry lock; \
    else \
        echo "A reviewed poetry.lock is required (ALLOW_UNLOCKED=1 is development-only)." >&2; \
        exit 1; \
    fi \
    && poetry sync --only main --no-ansi

FROM docker.io/library/python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS runtime

ENV PATH="/app/.venv/bin:${PATH}" \
    HOME=/home/api \
    DATA_PLATFORM_CACHE_DIR=/data/cache \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

RUN groupadd --system --gid 10001 api \
    && useradd --system --uid 10001 --gid 10001 --create-home \
        --home-dir /home/api --shell /usr/sbin/nologin api \
    && mkdir -p /data/cache/raw /data/cache/curated \
    && chown -R 10001:10001 /data/cache

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
# Poetry installs the root project in editable mode, so include its source.
COPY --from=builder /app/src /app/src
COPY --from=builder /app/LICENSE /app/LICENSE
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-m", "data_platform_api.runtime", "--healthcheck"]
CMD ["python", "-m", "data_platform_api.runtime"]
