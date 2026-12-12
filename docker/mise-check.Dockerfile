# syntax=docker/dockerfile:1
# Verifies the mise setup (mise.toml) on a clean, non-Nix Linux: install every tool, run
# `mise run setup`, `mise run test`, `mise run lint`, and check the service binaries resolve.
# A successful build == pass.  Run: mise run check:container   (or see docs/dev-environment-mise.md)
#   podman build -f docker/mise-check.Dockerfile -t hollow-mise-check .
# Build context: repo root. docker/mise-check.Dockerfile.dockerignore keeps .env, .state, .git
# out and, unlike the root .dockerignore, keeps tests/, flake.nix and process-compose.yaml.
FROM debian:bookworm-slim

# What mise itself needs (curl, certs, tar/xz/unzip for archives) plus git. Nothing else:
# no compiler, no Java, no Postgres, no Node; those come from mise.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git tar xz-utils unzip bzip2 \
 && rm -rf /var/lib/apt/lists/*

# Postgres refuses to run as root (tests/store start throwaway servers), so work as a user.
RUN useradd --create-home --uid 10002 dev
USER dev
ENV HOME=/home/dev
WORKDIR /home/dev/hollow

# mise, installed per https://mise.jdx.dev/getting-started.html (the official installer).
RUN curl -fsSL https://mise.run | sh
ENV PATH=/home/dev/.local/bin:/home/dev/.local/share/mise/shims:$PATH
# Not interactive-shell `mise activate`: shims plus the env block below stand in for it.
# Keep Node/Python from phoning home or prompting.
ENV MISE_YES=1 CI=1

COPY --chown=dev:dev . .
RUN mise trust && mise install

# `mise run` and `mise exec` load mise.toml's [env] (PATH additions, UV_*), so no activate hook.
RUN mise run setup
RUN mise run test
RUN mise run lint
RUN mise run check:toolchain

# Smoke: service binaries resolve and report the pinned major versions.
RUN mise exec -- sh -ec '\
    for b in initdb pg_ctl postgres psql pg_isready createdb kc.sh postgres-dev keycloak-dev \
             process-compose temporal pnpm node uv ruff gitleaks claude hollow-server java; do \
      printf "%-16s" "$b"; command -v "$b" || { echo MISSING; exit 1; }; \
    done; \
    pg_ctl --version; psql --version; java -version 2>&1 | head -1; node --version; \
    python --version; process-compose version | head -1; temporal --version; \
    claude --version; gitleaks version; pnpm --version; \
    test -f "$(dirname "$(command -v kc.sh)")/../conf/keycloak.conf"'
