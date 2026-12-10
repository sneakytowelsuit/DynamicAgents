#!/bin/sh
# Container entrypoint: fix ownership of the mounted volumes, optionally install a mounted Claude
# login, then drop root and exec the command.
set -eu

if [ "$(id -u)" -ne 0 ]; then
  exec "$@"   # started with --user: nothing to fix
fi

mkdir -p "${CLAUDE_CONFIG_DIR:-/data/claude}" /app/.state/sessions /app/.state/tickets
chown hollow:hollow /data /app/.state "${CLAUDE_CONFIG_DIR:-/data/claude}" /app/.state/sessions \
  /app/.state/tickets

# compose.claude-login.yaml mounts the host's ~/.claude/.credentials.json here (read-only). Copy it
# so the CLI can refresh tokens in the container without touching the host file.
if [ -f /run/hollow/claude-credentials.json ]; then
  install -o hollow -g hollow -m 600 /run/hollow/claude-credentials.json \
    "${CLAUDE_CONFIG_DIR:-/data/claude}/.credentials.json"
fi

exec setpriv --reuid=hollow --regid=hollow --init-groups "$@"
