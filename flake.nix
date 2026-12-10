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
      in
      {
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
              uv sync --quiet --all-extras
            fi
            export VIRTUAL_ENV="$PWD/.venv"
            export PATH="$PWD/.venv/bin:$PATH"
          '';
        };
      });
}
