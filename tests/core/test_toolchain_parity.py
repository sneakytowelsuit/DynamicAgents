"""mise.toml must pin the same python / node / postgres major.minor as the Nix devShell.

Parses both files as text (no Nix evaluation, no network). flake.nix selects python313,
nodejs_22 and postgresql_17 (and nix/*.nix pins postgresql_17 / jdk21_headless); mise.toml's
[tools] must say python 3.13, node 22, postgres 17 (and java 21).
Docs: docs/dev-environment-mise.md.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
POSTGRES_TOOL = "github:theseus-rs/postgresql-binaries"


def _mise_tools() -> dict[str, str]:
    data = tomllib.loads((ROOT / "mise.toml").read_text())
    out = {}
    for name, spec in data["tools"].items():
        out[name] = spec["version"] if isinstance(spec, dict) else str(spec)
    return out


def _flake() -> str:
    # strip comments so a mention in a comment cannot satisfy the match
    text = (ROOT / "flake.nix").read_text()
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _prefix(version: str, parts: int) -> tuple[str, ...]:
    return tuple(re.split(r"[.\-+]", version.removeprefix("temurin-"))[:parts])


def test_python_matches_flake():
    m = re.search(r"python\s*=\s*pkgs\.python(\d)(\d+)\b", _flake())
    assert m, "flake.nix: no `python = pkgs.pythonNNN`"
    assert _prefix(_mise_tools()["python"], 2) == (m.group(1), m.group(2))


def test_node_matches_flake():
    m = re.search(r"pkgs\.nodejs_(\d+)\b", _flake())
    assert m, "flake.nix: no pkgs.nodejs_NN"
    assert _prefix(_mise_tools()["node"], 1) == (m.group(1),)


def test_postgres_matches_flake_and_nix_wrapper():
    m = re.search(r"pkgs\.postgresql_(\d+)\b", _flake())
    assert m, "flake.nix: no pkgs.postgresql_NN"
    assert _prefix(_mise_tools()[POSTGRES_TOOL], 1) == (m.group(1),)
    wrapper = (ROOT / "nix" / "postgres-dev.nix").read_text()
    assert f"postgresql_{m.group(1)}" in wrapper


def test_java_matches_keycloak_wrapper():
    m = re.search(r"jdk(\d+)_headless", (ROOT / "nix" / "keycloak-dev.nix").read_text())
    assert m, "nix/keycloak-dev.nix: no jdkNN_headless"
    assert _prefix(_mise_tools()["java"], 1) == (m.group(1),)


def test_keycloak_matches_compose_image():
    compose = (ROOT / "compose.yaml").read_text()
    m = re.search(r"quay\.io/keycloak/keycloak:(\d+\.\d+)", compose)
    assert m, "compose.yaml: no keycloak image tag"
    assert _prefix(_mise_tools()["http:keycloak"], 2) == tuple(m.group(1).split("."))
