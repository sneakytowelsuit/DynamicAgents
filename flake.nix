{
  description = "hollow — a skill-composed, gate-guarded, harness-agnostic agent";

  inputs = {
    # Same channel as the system flake (dotfiles/nixos) so most paths are already in the store.
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = import nixpkgs {
          inherit system;
          config.allowUnfree = true; # claude-code is unfree
        };
        python = pkgs.python313;

        # NixOS-ism: manylinux wheels (pydantic-core, temporalio, grpc, ...) dlopen
        # libstdc++/libgcc_s/zlib from "standard" paths that don't exist on NixOS.
        # Without nix-ld we expose them via LD_LIBRARY_PATH inside the dev shell only.
        wheelRuntimeLibs = with pkgs; [ stdenv.cc.cc.lib zlib openssl ];

        # `callPackage file {}` = "call the function in `file`, filling its arguments by name
        # from pkgs". See nix/keycloak-dev.nix for the details.
        keycloak-dev = pkgs.callPackage ./nix/keycloak-dev.nix { };
        # Postgres for the session/event/approval stores; data in .state/postgres (nix/postgres-dev.nix).
        postgres-dev = pkgs.callPackage ./nix/postgres-dev.nix { };
        dev-stack = pkgs.callPackage ./nix/dev-stack.nix { inherit keycloak-dev postgres-dev; };
      in
      {
        # `packages` are things you BUILD (`nix build .#keycloak-dev`).
        packages = { inherit keycloak-dev postgres-dev dev-stack; default = dev-stack; };

        # `apps` are things you RUN (`nix run .#dev`): each points at an executable.
        apps = {
          dev = { type = "app"; program = pkgs.lib.getExe dev-stack; meta.description = "postgres + keycloak + api + web via process-compose"; };
          postgres = { type = "app"; program = pkgs.lib.getExe postgres-dev; meta.description = "Postgres only (127.0.0.1:5433, state in .state/postgres)"; };
          keycloak = { type = "app"; program = pkgs.lib.getExe keycloak-dev; meta.description = "Keycloak only (dev mode, state in .state/)"; };
        };

        devShells.default = pkgs.mkShell {
          packages = [
            python
            pkgs.uv
            pkgs.ruff
            pkgs.pyright

            # The Agent SDK wheel bundles a prebuilt `claude` binary that can't run on
            # NixOS without nix-ld; we use the nixpkgs build instead (see HOLLOW_CLAUDE_CLI).
            pkgs.claude-code

            # Phase 2/3 stack (Nix-native, no containers): web UI, workflows, IdP, orchestration.
            pkgs.nodejs_22
            pkgs.pnpm
            pkgs.temporal-cli
            pkgs.process-compose
            pkgs.keycloak
            keycloak-dev # our wrapper: Keycloak with state under .state/

            # Postgres: the server binaries (initdb, pg_ctl, psql, ...) also power the throwaway
            # databases that tests/store spins up; postgres-dev is our .state/-backed wrapper.
            pkgs.postgresql_17
            postgres-dev
          ];

          env = {
            # uv: use the Nix interpreter, never download a foreign (non-NixOS) Python.
            UV_PYTHON = "${python}/bin/python3";
            UV_PYTHON_DOWNLOADS = "never";
            UV_PROJECT_ENVIRONMENT = ".venv"; # VS Code's Python extension finds ./.venv
            HOLLOW_CLAUDE_CLI = "${pkgs.claude-code}/bin/claude";
            LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath wheelRuntimeLibs;
          };

          shellHook = ''
            if [ ! -d .venv ]; then
              echo "hollow: creating .venv with uv sync"
              uv sync --quiet
            fi
            export VIRTUAL_ENV="$PWD/.venv"
            export PATH="$PWD/.venv/bin:$PATH"
          '';
        };
      });
}
