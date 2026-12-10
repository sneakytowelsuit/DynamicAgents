# nix/dev-stack.nix — `nix run .#dev`: process-compose up, with this repo's process-compose.yaml.
#
# `writeShellApplication` + `runtimeInputs`: the produced script has these tools on PATH
# only while it runs. We list keycloak-dev (our wrapper), nodejs/pnpm (the `web` process)
# and the project's venv is picked up from PWD/.venv/bin (hollow-server) — see below.
# Because process-compose spawns children that inherit this PATH, the yaml can call
# `keycloak-dev` and `pnpm` by bare name.
{
  writeShellApplication,
  process-compose,
  postgres-dev, # likewise: our Postgres wrapper (nix/postgres-dev.nix)
  postgresql_17, # pg_isready/psql for the process-compose probe
  keycloak-dev, # passed explicitly from flake.nix (`inherit keycloak-dev;`), not from pkgs
  nodejs_22,
  pnpm,
  curl,
  temporal-cli, # `temporal server start-dev` for the optional temporal process (docs/temporal.md)
}:
writeShellApplication {
  name = "hollow-dev";
  runtimeInputs = [ process-compose postgres-dev postgresql_17 keycloak-dev nodejs_22 pnpm curl temporal-cli ];
  text = ''
    mkdir -p .state/logs
    # hollow-server lives in the uv-managed venv; the devShell puts it on PATH, but
    # `nix run` does not enter the devShell, so add it ourselves if present.
    if [ -d "$PWD/.venv/bin" ]; then export PATH="$PWD/.venv/bin:$PATH"; fi
    exec process-compose up -f process-compose.yaml "$@"
  '';
}
