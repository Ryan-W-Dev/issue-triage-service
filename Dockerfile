# Two stages: the first installs everything into a virtual environment, the second
# copies only that environment. The final image has no build tools, no git, no uv
# and no source checkout.

FROM python:3.13-slim AS builder

# git is needed because one dependency (my triage agent) is installed from GitHub.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# Pinned so a new uv release cannot change the build.
COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /bin/

# Use the image's Python instead of downloading another one.
ENV UV_PYTHON_DOWNLOADS=0 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Dependencies first, from the lock file only. This layer is rebuilt when the lock
# file changes, not on every source edit.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

# Then the project itself. --no-editable copies it into the environment, so the
# final stage does not need the source tree.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable


FROM python:3.13-slim

# Run as an unprivileged user: a bug in the service should not be root in the container.
RUN groupadd --system --gid 1001 app \
    && useradd --system --uid 1001 --gid app --no-log-init app

COPY --from=builder --chown=app:app /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PORT=8000

USER app
WORKDIR /app
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://localhost:{os.environ[\"PORT\"]}/health', timeout=4)"

# Apply migrations, then start the server. exec replaces the shell with uvicorn so
# it receives the stop signal directly and can shut down cleanly.
CMD ["sh", "-c", "triage-service migrate && exec uvicorn triage_service.api:app --host 0.0.0.0 --port ${PORT}"]
