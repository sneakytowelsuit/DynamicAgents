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
# * The script itself is scripts/dev/postgres-dev (plain bash, one source of truth for Nix and mise);
#   this file only supplies the Postgres binaries on PATH.
# * `writeShellApplication` adds `set -euo pipefail` and shellcheck-validates the script at build.
{
  writeShellApplication,
  postgresql_17,
  coreutils,
}:

writeShellApplication {
  name = "postgres-dev";
  runtimeInputs = [ postgresql_17 coreutils ];
  # The logic lives in scripts/dev/postgres-dev, shared with the mise setup (mise.toml).
  # `builtins.readFile` copies it into the store; its shebang line is just a comment here.
  text = builtins.readFile ../scripts/dev/postgres-dev;
}
