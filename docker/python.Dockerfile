# syntax=docker/dockerfile:1
# One image for api (hollow-server), runtime (python -m hollow.host.http) and migrate (hollow-migrate).
# Build context: repo root.  docker build -f docker/python.Dockerfile .
ARG PYTHON_IMAGE=python:3.13.18-slim-trixie
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.10

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS builder
COPY --from=uv /uv /uvx /bin/
# The venv lives at the same path in the final stage (same base image => same interpreter path).
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /build
# Space-separated optional-dependency groups from pyproject.toml.
ARG EXTRAS="claude server jev anthropic postgres demo temporal cedar policy dogwood"
COPY pyproject.toml uv.lock ./
# Dependencies first (cached until the lockfile changes). No dev group: pytest etc. stay out.
# hadolint ignore=SC2046
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project \
      $(for e in $EXTRAS; do printf -- '--extra %s ' "$e"; done)
# pyproject's `readme` is DESIGN.md and migrations/ is force-included into the wheel.
COPY DESIGN.md ./
COPY src ./src
COPY migrations ./migrations
# hadolint ignore=SC2046
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable \
      $(for e in $EXTRAS; do printf -- '--extra %s ' "$e"; done)

FROM ${PYTHON_IMAGE}
# bubblewrap sandboxes skill scripts (hollow.yaml script_sandbox: auto). Inside a container it only
# works if user namespaces are allowed (not under the default seccomp profile of rootless
# podman/docker); otherwise `auto` falls back to unsandboxed with a loud startup warning.
RUN apt-get update \
 && apt-get install -y --no-install-recommends bubblewrap \
 && rm -rf /var/lib/apt/lists/*
# util-linux's setpriv (already in the base image) lets the entrypoint drop root after fixing
# volume ownership; the app itself never runs as root.
RUN groupadd --system --gid 10001 hollow \
 && useradd --system --uid 10001 --gid hollow --home-dir /data --shell /usr/sbin/nologin hollow \
 && mkdir -p /data/claude /app/.state/sessions /app/.state/tickets \
 && chown -R hollow:hollow /data /app
COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
COPY hollow.yaml ./
COPY skills ./skills
COPY gates ./gates
COPY demo ./demo
COPY docker/entrypoint.sh /usr/local/bin/hollow-entrypoint
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HOME=/data \
    CLAUDE_CONFIG_DIR=/data/claude \
    HOLLOW_CONFIG=/app/hollow.yaml \
    HOLLOW_HOST=0.0.0.0
# /app/.state/sessions = per-session workspaces (hollow.yaml workspace_root); /data = HOME + Claude config.
VOLUME ["/app/.state", "/data"]
EXPOSE 8000
ENTRYPOINT ["hollow-entrypoint"]
CMD ["hollow-server"]
