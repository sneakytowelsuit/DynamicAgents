# nix/podman.nix: rootless Podman, project-scoped, with NO NixOS system changes.
#
# Why this works without `virtualisation.podman.enable`:
# * The nixpkgs `podman` package already bundles its runtime helpers (conmon, crun, netavark,
#   aardvark-dns, pasta) under libexec/podman, so no system packages are needed for those.
# * The only parts that genuinely need the system are the setuid `newuidmap`/`newgidmap`
#   helpers and a subuid/subgid range for your user. NixOS already provides both
#   (/run/wrappers/bin, /etc/subuid) for every normal user.
# * What the NixOS module would normally write to /etc/containers (policy.json,
#   registries.conf) we generate into the Nix store instead, and point Podman at it with the
#   CONTAINERS_* environment variables it reads.
#
# NIX CONCEPTS
# * Unlike the other nix/*.nix files, this returns an ATTRIBUTE SET (several related things),
#   not one derivation, so flake.nix uses `import ./nix/podman.nix { inherit pkgs; }` instead
#   of callPackage.
# * `pkgs.writeText` and `(pkgs.formats.toml {}).generate` turn Nix values into files in
#   /nix/store. Their store paths are immutable, so the config can't drift.
# * `builtins.toJSON` / `formats.toml` mean we write the config as Nix data and let Nix
#   serialise it, instead of hand-writing JSON/TOML strings.
{ pkgs }:
let
  inherit (pkgs) lib;

  # Image signature policy. "accept anything" is also the NixOS module's default
  # (virtualisation.containers.policy). For a demo stack pulling public images that's fine;
  # tighten it with per-registry `signedBy` rules if you ever need to.
  policy = pkgs.writeText "policy.json" (builtins.toJSON {
    default = [ { type = "insecureAcceptAnything"; } ];
  });

  # Lets `postgres:17` style short names resolve (compose files often use them).
  registries = (pkgs.formats.toml { }).generate "registries.conf" {
    unqualified-search-registries = [ "docker.io" "quay.io" "ghcr.io" ];
    short-name-mode = "permissive";
  };

  env = {
    CONTAINERS_POLICY_JSON = "${policy}";
    CONTAINERS_REGISTRIES_CONF = "${registries}";
  };

  # `lib.mapAttrsToList` turns { K = v; } into a list we join into `export K='v'` lines;
  # `lib.escapeShellArg` quotes safely.
  exports = lib.concatStringsSep "\n"
    (lib.mapAttrsToList (k: v: "export ${k}=${lib.escapeShellArg v}") env);

  # The Docker-compatible API socket that `docker-compose` talks to. It lives in
  # $XDG_RUNTIME_DIR (per-user tmpfs), so we compute it at runtime, not at Nix build time.
  sockSnippet = ''
    sock="''${XDG_RUNTIME_DIR:?XDG_RUNTIME_DIR is not set}/hollow-podman.sock"
    export DOCKER_HOST="unix://$sock"
  '';

  # Foreground API service (handy to watch its logs): `nix run .#podman-service`.
  service = pkgs.writeShellApplication {
    name = "hollow-podman-service";
    runtimeInputs = [ pkgs.podman ];
    text = ''
      ${exports}
      ${sockSnippet}
      echo "podman Docker-compatible API on $DOCKER_HOST (Ctrl-C to stop)" >&2
      exec podman system service --time=0 "$DOCKER_HOST"
    '';
  };

  # `docker-compose` against Podman: `nix run .#compose -- up --build`.
  # If the API socket isn't up, it starts one in the background with an idle timeout.
  # Containers keep running without it, because conmon supervises them, not the API service.
  compose = pkgs.writeShellApplication {
    name = "hollow-compose";
    runtimeInputs = [ pkgs.podman pkgs.docker-compose pkgs.coreutils ];
    text = ''
      ${exports}
      ${sockSnippet}
      if ! podman --remote --url "$DOCKER_HOST" version >/dev/null 2>&1; then
        echo "hollow-compose: starting podman API on $DOCKER_HOST" >&2
        podman system service --time=900 "$DOCKER_HOST" >/dev/null 2>&1 &
        for _ in $(seq 100); do
          [ -S "$sock" ] && break
          sleep 0.1
        done
      fi
      exec docker-compose "$@"
    '';
  };
in
{
  inherit env service compose;
  packages = [ pkgs.podman pkgs.docker-compose service compose ];
  # For the devShell: plain `podman ...` and `docker-compose ...` work with the same config.
  shellHook = ''
    ${exports}
    export DOCKER_HOST="unix://''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/hollow-podman.sock"
  '';
}
