# Dev stack (Keycloak + API + web)

Layer: demonstration. The spec is in [`spec/`](../spec/).

No containers: everything is a Nix-provided process supervised by process-compose.
Without Nix, `mise run dev` runs the same stack ([`dev-environment-mise.md`](dev-environment-mise.md)).
All mutable state lives under `./.state/` (gitignored): `.state/keycloak`, `.state/logs`.

## Up / down

```sh
nix run .#dev          # process-compose TUI: keycloak -> api -> web (ordered by health checks)
nix run .#keycloak     # Keycloak alone
keycloak-dev reset     # (inside the devShell) wipe Keycloak state; realm is re-imported next start
```

Stop with `F10` / Ctrl-C in the TUI, or `process-compose down` from another terminal.
First Keycloak boot copies the distribution (~170 MB) and augments it (~1 min); later boots take seconds.
The realm file is imported **only when the realm does not exist**; after editing
`keycloak/realm-hollow.json` (and `git add`-ing it, flakes only see tracked files) run `keycloak-dev reset`.

| What | URL |
|---|---|
| Keycloak console | http://localhost:8180 (admin / admin, dev only) |
| OIDC discovery | http://localhost:8180/realms/hollow/.well-known/openid-configuration |
| API | http://localhost:8000 (`/healthz`) |
| Web | http://localhost:5173 |
| Temporal (phase 3, commented out in process-compose.yaml) | 7233 / UI 8233 |

## Realm `hollow`

* Realm roles, with composites: `user` < `senior` < `manager` < `director` < `admin`
  (each is a composite of the one below, so tokens carry the expanded set). `user` is the
  realm default role. Functional roles: `oncall`, `dba`, `release-manager`.
* Clients: `hollow-web` (public, auth code + PKCE S256, redirect `http://localhost:5173/*`, audience mapper -> `hollow-api`),
  `hollow-api` (bearer-only; audience target), `hollow-dev-cli` (password grant, **testing only**, also has the audience mapper).
* Access tokens: `aud` contains `hollow-api`; `realm_access.roles` lists all effective roles.

### Users (password for all: `password`)

| user | roles you assign | effective roles in token |
|---|---|---|
| alice | user | user |
| bob | senior, oncall | user, senior, oncall |
| carol | manager | user, senior, manager |
| dave | director | user, senior, manager, director |
| erin | admin | user ... admin |
| frank | user, release-manager | user, release-manager |
| grace | senior, dba | user, senior, dba |

### Gate matrix (gates in `gates/example.py`)

Pass = may get through the gate; Approve = may approve an ASK on that gate (never their own request).

| gate | rule | alice | bob | carol | dave | erin | frank | grace |
|---|---|---|---|---|---|---|---|---|
| `on_call_role` | role oncall | no | pass | no | no | no | no | no |
| `manager_or_above` | level >= manager | no | no | pass | pass | pass | no | no |
| `release_approved` (ASK) approve | role release-manager OR level >= director | no | no | no | approve | approve | approve | no |
| any gate without own policy: approve | admin only | no | no | no | no | approve | no | no |

Note: admin (erin) does not hold `oncall`, so she does not pass `on_call_role` (functional roles are not implied by level).
Self-approval is always denied: if frank requests a release, dave/erin must approve.

## Getting a token for curl

```sh
TOKEN=$(curl -s http://localhost:8180/realms/hollow/protocol/openid-connect/token \
  -d grant_type=password -d client_id=hollow-dev-cli \
  -d username=bob -d password=password | jq -r .access_token)

# inspect claims
echo "$TOKEN" | cut -d. -f2 | base64 -d 2>/dev/null | jq '{aud, realm_access, preferred_username}'

curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/...
```

Verified output for bob: `aud = hollow-api`, `realm_access.roles = [oncall, senior, user]`.
Password grant is disabled on `hollow-web` (HTTP 400).

## Nix concepts used here

* **The store is read-only.** `/nix/store/<hash>-name` is immutable. Anything that must write
  (Keycloak's DB, augmentation, logs) needs a copy elsewhere: `nix/keycloak-dev.nix` copies the
  store tree into `.state/keycloak/home` once per Keycloak version (it records the source store path in a stamp file).
* **`callPackage`**: calls a function-file, filling its named arguments from `pkgs`. `flake.nix` uses
  `pkgs.callPackage ./nix/keycloak-dev.nix { }`; extra args (like `keycloak-dev` for `dev-stack.nix`) go in the `{ }`.
* **`writeShellApplication`**: turns a script into a store package with `set -euo pipefail`, build-time
  shellcheck, and `runtimeInputs` placed on PATH for that script only.
* **String interpolation**: `${pkg}` inserts a store path (and creates a dependency); inside `'' ... ''`
  write `''${VAR}` for a literal shell `${VAR}`. A path literal like `../keycloak/realm-hollow.json` is copied into the store when interpolated.
* **`packages` vs `apps` vs `devShells`**: packages are built (`nix build .#x`), apps are run
  (`nix run .#x`, an executable path), devShells are environments (`nix develop` / direnv).
* **Flakes see only git-tracked files.** New files need `git add` (even `git add -N`) before Nix can see them.
* **`getExe`**: `lib.getExe pkg` finds the main executable (`meta.mainProgram`).

## Postgres (session / event / approval stores)

Postgres comes from nixpkgs (`postgresql_17`), no containers. `nix run .#postgres` runs it alone;
`nix run .#dev` starts it first (process `postgres`, health-checked) and the `api` waits for it.

* Data: `.state/postgres` (created by `initdb` on first run, trust auth, local only). Delete the
  directory to start fresh.
* Listens on `127.0.0.1:5433` (not 5432, so it never clashes with a system Postgres) and on a
  unix socket in `.state/postgres-sock`. Database `hollow` is created if missing.
* The api gets `HOLLOW_DATABASE_URL=postgresql://localhost:5433/hollow`. Unset it and the
  in-memory stores are used.
* Schema: plain SQL in `migrations/NNNN_name.sql`, applied by `hollow-migrate` (also run
  automatically by `open_stores(dsn)`); applied versions live in the `schema_migrations` table.
* Nix notes: `nix/postgres-dev.nix` is a `writeShellApplication` (the Nix-built shell script
  puts the Postgres binaries on its PATH); the devShell also has `initdb`/`pg_ctl`, which
  `tests/store` uses to start a throwaway server on a random port.
* Quick look: `psql -h 127.0.0.1 -p 5433 hollow`.
