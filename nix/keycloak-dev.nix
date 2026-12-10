# nix/keycloak-dev.nix — a dev-mode Keycloak that keeps ALL mutable state in ./.state/keycloak.
#
# NIX CONCEPTS (read me)
#
# * This file is a *function*. `{ a, b, ... }: body` takes an attribute set and returns
#   a value (here: a derivation). flake.nix runs it with `pkgs.callPackage ./nix/keycloak-dev.nix { }`.
#   `callPackage` looks at the argument names below and fills each one in from `pkgs`
#   automatically (writeShellApplication -> pkgs.writeShellApplication, ...). That is why
#   packages in nixpkgs list their dependencies as plain function arguments.
#
# * Why not just run `kc.sh` from the store? /nix/store is mounted read-only and every
#   path in it is immutable by design (its hash is the hash of its contents). Keycloak
#   wants to write: (1) `start-dev` re-"augments" itself (rewrites lib/quarkus/*), (2) it
#   reads realm files from <home>/data/import, (3) it logs and caches under <home>.
#   So at runtime we make a *writable copy* of the store tree under .state/ and run that.
#   The copy is keyed on the store path: if nixpkgs bumps Keycloak, the path changes and
#   the wrapper re-copies. Only the bulky, rebuildable home is wiped; the database lives
#   outside it (see KC_DB_URL_PATH), so users/sessions survive an upgrade.
#
# * `writeShellApplication` builds a bash script into the store, adds `set -euo pipefail`,
#   runs shellcheck on it at build time, and puts `runtimeInputs` on PATH *for that script
#   only* (it does not leak into your shell). Nix string interpolation `${pkg}` inserts the
#   package's store path and makes the script depend on it. In an indented string ('' ... ''),
#   a literal shell `${VAR}` must be written `''${VAR}` to stop Nix interpreting it.
{
  lib,
  writeShellApplication,
  keycloak,        # the nixpkgs Keycloak build (pre-built Quarkus distribution)
  jdk21_headless,  # Java runtime; the stock kc.sh wrapper pins this, we replicate it
  coreutils,
  curl,
}:

let
  # A path literal pointing into the flake source. Nix copies the file into the store
  # when it is interpolated, giving us an immutable, hash-addressed realm file.
  # (Flakes only see git-tracked files, so `git add keycloak/realm-hollow.json` first.)
  defaultRealmFile = ../keycloak/realm-hollow.json;
in
writeShellApplication {
  name = "keycloak-dev";

  # Everything the script calls, besides bash builtins. Becomes PATH for the script.
  runtimeInputs = [ coreutils curl jdk21_headless ];

  text = ''
    # --- configuration (override via environment) -------------------------------------
    state_root="''${HOLLOW_STATE_DIR:-$PWD/.state}/keycloak"
    port="''${KEYCLOAK_PORT:-8180}"
    realm_file="''${HOLLOW_REALM_FILE:-${defaultRealmFile}}"
    home="$state_root/home"    # writable copy of the Keycloak distribution
    data="$state_root/data"    # H2 database; survives re-copies of $home

    # `keycloak-dev reset` wipes everything (users, sessions, re-imports the realm next start).
    if [ "''${1:-}" = "reset" ]; then
      rm -rf "$state_root"
      echo "keycloak-dev: removed $state_root"
      exit 0
    fi

    # --- 1. writable copy of the immutable store tree ---------------------------------
    stamp="$home/.copied-from"
    if [ "$(cat "$stamp" 2>/dev/null || true)" != "${keycloak}" ]; then
      echo "keycloak-dev: copying ${keycloak} -> $home (one-off, ~170MB)"
      rm -rf "$home"
      mkdir -p "$home"
      # Plain cp keeps the exec bits; store files are r-xr-xr-x, so then add u+w to make
      # the copy writable (Keycloak rewrites lib/quarkus/* during augmentation).
      cp -r --no-preserve=ownership "${keycloak}/." "$home/"
      chmod -R u+w "$home"
      echo "${keycloak}" > "$stamp"
    fi

    # --- 2. realm import (only applied when the realm doesn't exist yet) --------------
    mkdir -p "$home/data/import" "$data"
    cp --no-preserve=mode "$realm_file" "$home/data/import/realm-hollow.json"

    # --- 3. environment ---------------------------------------------------------------
    export JAVA_HOME="${jdk21_headless}"
    export KC_HOME_DIR="$home"
    export KC_CONF_DIR="$home/conf"
    export KC_DB_URL_PATH="$data/keycloak"       # dev-file H2 database, outside $home
    export KC_BOOTSTRAP_ADMIN_USERNAME=admin     # DEV ONLY credentials
    export KC_BOOTSTRAP_ADMIN_PASSWORD=admin
    export KC_HTTP_PORT="$port"
    export KC_HOSTNAME_STRICT=false
    # JAVA_OPTS: keep the JVM's scratch files in our state dir too.
    export JAVA_OPTS="-Djava.io.tmpdir=$state_root/tmp"
    mkdir -p "$state_root/tmp"

    echo "keycloak-dev: http://localhost:$port  (admin/admin)  realm: hollow"

    # We exec the *unwrapped* script from our copy. The store's kc.sh is a tiny binary that
    # re-execs the store's .kc.sh-wrapped; going through it would put us back in the store.
    exec "$home/bin/.kc.sh-wrapped" start-dev --http-port "$port" --import-realm
  '';

  meta = {
    description = "Keycloak dev-mode launcher with mutable state under ./.state/keycloak";
    mainProgram = "keycloak-dev";
    platforms = lib.platforms.linux;
  };
}
