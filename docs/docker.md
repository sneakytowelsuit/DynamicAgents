# Docker demo stack

Layer: demonstration. The spec is in [`spec/`](../spec/).

The whole stack in containers, for a machine without Nix: Keycloak, Postgres, the API (control
plane), the web UI and, from Phase 3a, a one-shot migrator and the agent runtime.
For the Nix flow see [dev-stack.md](dev-stack.md) (users, roles and gate matrix are the same).

> Demo only. It ships `admin/admin`, `hollow/hollow`, a fixed runtime secret and Keycloak in
> `start-dev` mode over plain HTTP. Do not expose these ports beyond localhost.

## Prerequisites

* Docker Engine 24+ with Compose v2.24+ (`docker compose version`), or Docker Desktop. Podman
  works if it provides the `docker compose` plugin (not tested).
* Ports free on the host: 5173 (web), 8000 (api), 8180 (Keycloak), 5433 (Postgres).
* Internet for the first build (images, PyPI, npm). First build takes a few minutes.
* A model credential (below). Without one the UI and approvals still load, but agent turns fail.

## Configure Claude access

The same three options are summarised in the header comment of `compose.yaml`.

Create `.env` next to `compose.yaml` (it is gitignored):

```sh
# .env
ANTHROPIC_API_KEY=sk-ant-...        # option A: API key (works everywhere)
# CLAUDE_CODE_OAUTH_TOKEN=...       # option B: subscription token from `claude setup-token` (any OS)
# TYPESAFE_API_KEY=...              # optional: enables the Jev router backend
# HOLLOW_MODEL=claude-sonnet-5-5    # optional: override harness.model from hollow.yaml
# HOLLOW_RUNTIME_SECRET=...         # optional: Phase 3a api<->runtime HMAC secret
```

Option B, personal use on any OS: run `claude setup-token` on your machine and put the printed
token in `.env` as `CLAUDE_CODE_OAUTH_TOKEN`. A subscription login is personal, so don't use it
for a stack other people use.

Option C, personal use on Linux/WSL: mount your existing `claude` login with the override file
(macOS keeps the login in the Keychain, so use option B there):

```sh
docker compose -f compose.yaml -f compose.claude-login.yaml up --build
```

It mounts `~/.claude/.credentials.json` (override with `CLAUDE_CREDENTIALS_FILE`) read-only at a
staging path; the entrypoint copies it into the container's own Claude config volume, so token
refresh never writes to your host file. The Claude CLI is the one bundled in the `claude-agent-sdk`
wheel (glibc, runs on the Debian image); `HOLLOW_CLAUDE_CLI` is deliberately unset.

## Run

```sh
docker compose up --build        # keycloak + postgres + api + web
```

Startup order is enforced by health checks: Keycloak (first boot ~1 min) -> api -> web.

| What | URL |
|---|---|
| Web UI | http://localhost:5173 |
| API | http://localhost:8000/healthz (also proxied at http://localhost:5173/api) |
| Keycloak console | http://localhost:8180 (admin / admin) |
| Postgres | `postgresql://hollow:hollow@localhost:5433/hollow` |

Pinned images (all publish linux/amd64 and linux/arm64, so Apple Silicon runs natively):
`quay.io/keycloak/keycloak:26.8.2` (same version as the Nix stack), `postgres:17.12`,
`python:3.13.18-slim-trixie`, `ghcr.io/astral-sh/uv:0.13.10`, `node:22.24.0-slim`
(pnpm 12.9.0 from npm), `nginx:1.30.9-alpine`.

### Phase 3a services (migrate + runtime)

Behind the `phase3a` profile, because they need `hollow-migrate` and `hollow.host.http`:

```sh
docker compose -f compose.yaml -f compose.phase3a.yaml --profile phase3a up --build
```

`compose.phase3a.yaml` switches the api to Postgres stores and to calling `runtime` over HTTP
(`HOLLOW_DATABASE_URL`, `HOLLOW_RUNTIME_URL=http://runtime:8080`, shared `HOLLOW_RUNTIME_SECRET`);
`migrate` runs once (`hollow-migrate`) and `runtime` starts after it. Without the override the
api ignores the database and runs the agent in-process (the pre-3a behaviour). When Phase 3a is
final, fold the override into `compose.yaml` and drop the profile.

## Demo users

Password for every user is `password`; roles and the gate matrix are in
[dev-stack.md](dev-stack.md#users-password-for-all-password). Short version: `alice` (user),
`frank` (release-manager), `dave`/`erin` (director/admin level) can approve releases.

## Approval walkthrough

1. Open http://localhost:5173 in a normal window, sign in as `alice` / `password`.
2. Send: "Draft release notes for 1.2.0: feat: add X, fix: repair Y". The `release-notes` skill is
   gated by `release_approved`, so the turn pauses with a pending approval.
3. In a private window (separate session), sign in as `frank` / `password` (release-manager),
   open Approvals and approve. Alice cannot approve her own request.
4. Back in alice's window the session resumes and the release notes are produced.

## Teardown and reset

```sh
docker compose down            # stop, keep data (Keycloak users/sessions, Postgres, workspaces)
docker compose down -v         # also delete volumes: full reset
docker compose build --no-cache web   # after changing VITE_* build args
```

Keycloak imports `keycloak/realm-hollow.json` only when the realm does not exist. After editing the
realm file, `docker compose down -v` (or just `docker compose rm -sf keycloak && docker volume rm hollow_keycloak-data`).

Volumes: `keycloak-data`, `postgres-data`, `hollow-state` (`/app/.state`, session workspaces),
`hollow-claude` (`/data`, Claude config and login copy).

## How it hangs together

* Browser -> `localhost:5173` (nginx: static SPA + `/api` proxy to `api:8000`, SSE-safe: no
  buffering/gzip, 1 h read timeout).
* Browser -> `localhost:8180` for login. The SPA bundle is built with
  `VITE_OIDC_AUTHORITY=http://localhost:8180/realms/hollow` (compose build args on `web`).
* Keycloak runs with `KC_HOSTNAME=http://localhost:8180`, so tokens always carry
  `iss=http://localhost:8180/realms/hollow`. The api validates that issuer but fetches keys from
  `HOLLOW_OIDC_JWKS_URL=http://keycloak:8080/...` on the compose network.
* One Python image (`docker/python.Dockerfile`) serves api, runtime and migrate; the container
  starts as root only to fix volume ownership, then drops to uid 10001 (`setpriv`).
  `hollow.yaml`, `skills/` and `gates/` are baked in; rebuild after editing them.

## Troubleshooting

* **401 from the API / "invalid issuer"**: the token issuer differs from `HOLLOW_OIDC_ISSUER`.
  Always open the UI via `http://localhost:5173` (not 127.0.0.1 or a LAN name) and keep
  `KC_HOSTNAME`, the `web` build arg and `HOLLOW_OIDC_ISSUER` identical.
* **Login redirects to a Keycloak error "Invalid redirect uri"**: the realm only allows
  `http://localhost:5173/*`; don't remap the web port. Demoing from another machine needs the realm
  edited and `VITE_OIDC_AUTHORITY` / `KC_HOSTNAME` changed to a name that machine can reach.
* **Port already in use**: stop the Nix stack (`process-compose down`) or a local Postgres on 5433.
  Don't change 5173/8180 (see above); 8000 and 5433 may be remapped freely.
* **api stays "starting"**: `docker compose logs keycloak` (first boot is slow; healthcheck allows
  ~4 min). `docker compose ps` shows health.
* **Turns fail with auth errors**: check `ANTHROPIC_API_KEY` reached the container
  (`docker compose exec api printenv ANTHROPIC_API_KEY`) or that the credentials file exists.
  An expired subscription login must be refreshed on the host (`claude`) and the api restarted.
* **Apple Silicon / arm64**: every image is multi-arch; no emulation needed. The `claude` binary
  comes from the `manylinux_2_17_aarch64` wheel.
* **Stale web UI after changing build args**: `docker compose build --no-cache web`.
