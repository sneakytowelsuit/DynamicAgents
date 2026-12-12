# Dev environment with mise (no Nix)

Layer: demonstration. The spec is in [`spec/`](../spec/).

The primary setup is the Nix flake plus direnv (`flake.nix`, `.envrc`). [mise](https://mise.jdx.dev)
is a peer for developers who do not use Nix: `mise.toml` gives the same toolchain, environment and
tasks on Linux and macOS, from prebuilt binaries (nothing compiles from source).

```sh
curl https://mise.run | sh        # or your package manager; see mise.jdx.dev/getting-started
mise trust && mise install        # tools from mise.toml (Postgres, Keycloak and Java included)
mise run setup                    # uv sync (dev group, all extras) + pnpm -C web install
mise run dev                      # Postgres, Keycloak, tickets, API, web via process-compose
```

Activate mise in your shell (`eval "$(mise activate zsh)"`) so `[env]` (PATH, `.env`) applies in the
prompt; `mise run <task>` and `mise exec -- <cmd>` apply it without activation.

## Tools

| Nix (devShell) | mise `[tools]` | Backend | Notes |
|---|---|---|---|
| `python313` | `python = "3.13"` | core | python-build-standalone, prebuilt |
| `nodejs_22` | `node = "22"` | core | |
| `uv` | `uv` | aqua | |
| `ruff` | `ruff` | aqua | |
| `pyright` | `npm:pyright` | npm | |
| `pnpm` | `pnpm` | aqua | |
| `process-compose` | `process-compose` | aqua | |
| `temporal-cli` | `temporal` | aqua | |
| `claude-code` | `claude` | aqua (`anthropics/claude-code`) | for `claude setup-token`; see `HOLLOW_CLAUDE_CLI` below |
| `postgresql_17` | `github:theseus-rs/postgresql-binaries` | github | `initdb`, `pg_ctl`, `postgres`, `psql`, `pg_isready`, `createdb` |
| `keycloak` | `http:keycloak` (release tarball) | http | `kc.sh` on PATH |
| `jdk21_headless` | `java = "temurin-21"` | core | Keycloak 26 needs Java 21+ |
| (gitleaks, for `secrets:scan`) | `gitleaks` | aqua | |
| `keycloak-dev`, `postgres-dev` | `scripts/dev/` on PATH | in-repo | same scripts as Nix, below |

Optional: `mise use npm:@openai/codex` for the Codex harness ([`harness-codex.md`](harness-codex.md)).

## Environment

| `flake.nix` | `mise.toml` |
|---|---|
| `UV_PYTHON`, `UV_PYTHON_DOWNLOADS=never` | `UV_PYTHON_DOWNLOADS=never`; uv finds mise's Python on PATH |
| `UV_PROJECT_ENVIRONMENT=.venv`, `.venv/bin` on PATH, `VIRTUAL_ENV` | same, via `[env]`. **uv owns `.venv`** (created by `mise run setup`); mise's `_.python.venv` is not used, so there is one owner |
| `dotenv_if_exists .env` | `_.file = ".env"` (optional, gitignored, redacted) |
| `HOLLOW_CLAUDE_CLI` = nixpkgs `claude` | **unset.** It exists because the SDK wheel's bundled `claude` cannot run on NixOS; hollow falls back to the bundled binary elsewhere (`router/factory.py`) |
| `LD_LIBRARY_PATH` for wheels | not needed off NixOS |
| `CODEX_HOME`, `HOLLOW_CODEX_*` | not set by either setup; see [`harness-codex.md`](harness-codex.md) |

## Tasks (`mise tasks`)

| Task | Does | Nix equivalent |
|---|---|---|
| `setup` | `uv sync`, `pnpm -C web install` | devShell `shellHook` (`uv sync`) |
| `dev` | process-compose stack | `nix run .#dev` |
| `postgres` | Postgres on 127.0.0.1:5433 (`HOLLOW_PG_PORT`, `HOLLOW_STATE_DIR` override) | `nix run .#postgres` |
| `keycloak` | Keycloak dev mode on :8180 (`keycloak-dev reset` wipes state) | `nix run .#keycloak` |
| `test`, `lint`, `fmt` | pytest, `ruff check` + `ruff format --check`, ruff autofix | |
| `web:test`, `web:build` | vitest, `tsc -b && vite build` | |
| `compose` | docker or podman compose (`scripts/dev/compose`) | `nix run .#compose` |
| `e2e` | `scripts/smoke.py` (spends Claude tokens) | |
| `secrets:scan` | `gitleaks git` | |
| `check:toolchain` | python/node/postgres parity with `flake.nix` | |
| `check:container` | clean-Debian verification, below | |

Extra arguments pass through: `mise run test -- -k gates`.

## One set of service scripts

`scripts/dev/postgres-dev` and `scripts/dev/keycloak-dev` are plain bash and the only
implementation. `nix/postgres-dev.nix` and `nix/keycloak-dev.nix` embed them with
`builtins.readFile` and add only Nix specifics: binaries on PATH, `KEYCLOAK_DIST` (the nixpkgs
build), `JAVA_HOME` and the store copy of the realm. Under mise, `[env] _.path` puts
`scripts/dev` on PATH, so `process-compose.yaml` (`command: keycloak-dev`) works unchanged, and
`keycloak-dev` finds the distribution from the `kc.sh` mise puts on PATH. Keycloak always runs
from a writable copy in `.state/keycloak/home`, never from the install.

## Not provided by mise

* **bubblewrap** (skill-script sandbox, [`identity.md`](identity.md)): Linux only, install from your
  package manager (`apt install bubblewrap`, `dnf install bubblewrap`). It is absent on macOS.
  With `script_sandbox: auto` hollow falls back to unsandboxed scripts with a loud warning at
  startup; six `tests/gateway/test_sandbox.py` tests skip. Do not use `bwrap` mode without it.
* **Docker or Podman** for `compose`: system-level (daemon or user namespaces); install Docker
  Desktop, Podman or Colima. The Nix setup's rootless Podman wrapper has no mise counterpart.
* The Nix-only conveniences: the `.direnv` cache and GC root, and hollow-compose/podman-service.

## macOS notes

* Apple Silicon and Intel are supported by every backend above (check with `mise install`).
* No bubblewrap, so scripts run unsandboxed. Containers need Docker Desktop, Colima or Podman machine.
* Subscription login for the containers: use `claude setup-token` ([`docker.md`](docker.md)); the
  credentials file mount is Linux/WSL only.
* `keycloak-dev` and `postgres-dev` use no GNU-only flags. Keep that when editing them.
* Not tested on macOS: only Linux (Debian) was verified, see below.

## Keeping the setups in sync

Bumping Python, Node, Postgres or Java means editing both `flake.nix` (or `nix/*.nix`) and
`mise.toml`. `tests/core/test_toolchain_parity.py` (runs in `mise run test`, or alone as
`mise run check:toolchain`) parses both files offline and fails when the Python, Node or Postgres
major.minor, the Java major, or the Keycloak major.minor (against `compose.yaml`) differ. Other
tools (uv, ruff, pnpm, ...) are pinned to the nixpkgs versions at the time of writing but are not
checked. If you change a service script, change `scripts/dev/` only.

## Verification

`mise run check:container` (or `podman build -f docker/mise-check.Dockerfile -t hollow-mise-check .`,
same with `docker`) builds a clean `debian:bookworm-slim` image with only curl, git and archive
tools, installs mise, then runs `mise install`, `mise run setup`, `test`, `lint`,
`check:toolchain`, and checks that `initdb`, `pg_ctl`, `kc.sh`, `process-compose` and the rest
resolve. The build passing is the result. The filter `docker/mise-check.Dockerfile.dockerignore`
keeps `.env`, `.state` and `.git` out of the context. Tests that need bubblewrap, a Codex
install, live Keycloak URLs or API keys skip.
