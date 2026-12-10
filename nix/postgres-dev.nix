# nix/postgres-dev.nix — a dev Postgres whose data lives in ./.state/postgres (no containers).
#
# NIX CONCEPTS (same patterns as nix/keycloak-dev.nix)
#
# * This file is a function; flake.nix calls it with `pkgs.callPackage ./nix/postgres-dev.nix { }`
#   and callPackage fills the arguments below from `pkgs` by name.
# * `postgresql_17` is the nixpkgs server package. It is a *derivation* (a build result in
#   /nix/store); `${postgresql}/bin/initdb` interpolates its store path into the script, which
#   also makes the script depend on it. We do not need `runtimeInputs` for the same reason,
#   but listing it keeps `pg_isready`/`psql` on PATH for the script too.
# * The store is read-only, so Postgres's *data directory* must live outside it: .state/postgres.
#   `initdb` creates it on the first run; later runs see PG_VERSION and skip straight to starting.
# * `writeShellApplication` adds `set -euo pipefail` and shellcheck-validates the script at build.
{
  writeShellApplication,
  postgresql_17,
  coreutils,
}:

writeShellApplication {
  name = "postgres-dev";
  runtimeInputs = [ postgresql_17 coreutils ];
  text = ''
    # Everything is overridable from the environment; these are the dev defaults.
    # (Write shell variable-expansion as quote-quote-dollar-brace so Nix does not interpolate it.)
    state="''${HOLLOW_STATE_DIR:-$PWD/.state}"
    data="$state/postgres"
    sockdir="$state/postgres-sock"   # unix socket directory (must be short: <=107 chars total)
    port="''${HOLLOW_PG_PORT:-5433}" # not 5432, so it never clashes with a system Postgres
    mkdir -p "$state" "$sockdir"

    # First run only: create the cluster. `trust` auth is fine because we listen on
    # loopback + a socket inside our own directory only. Idempotent via the PG_VERSION marker.
    if [ ! -f "$data/PG_VERSION" ]; then
      echo "postgres-dev: initialising cluster in $data"
      initdb --pgdata="$data" --username="$USER" --auth=trust --encoding=UTF8 --no-instructions
    fi

    # Start the server in the background (pg_ctl -w waits until it accepts connections),
    # make sure the `hollow` database exists, then stay in the foreground until signalled.
    # We run `postgres` itself in the foreground (exec) so process-compose can supervise it.
    postgres -D "$data" -c listen_addresses=127.0.0.1 -c port="$port" \
      -c unix_socket_directories="$sockdir" -c fsync=off -c synchronous_commit=off &
    pg_pid=$!
    trap 'kill -TERM "$pg_pid" 2>/dev/null; wait "$pg_pid"' TERM INT

    # Wait for readiness, then create the database if missing (idempotent).
    until pg_isready -q -h 127.0.0.1 -p "$port" -d postgres; do
      kill -0 "$pg_pid" 2>/dev/null || { echo "postgres-dev: server exited early" >&2; exit 1; }
      sleep 0.2
    done
    if ! psql -h 127.0.0.1 -p "$port" -d postgres -Atqc \
        "SELECT 1 FROM pg_database WHERE datname = 'hollow'" | grep -q 1; then
      createdb -h 127.0.0.1 -p "$port" hollow
      echo "postgres-dev: created database hollow"
    fi
    echo "postgres-dev: ready on 127.0.0.1:$port (socket dir $sockdir)"
    wait "$pg_pid"
  '';
}
