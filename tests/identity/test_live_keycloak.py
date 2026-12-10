"""Live test against a real Keycloak. Runs only when HOLLOW_KC_TEST_URL is set, e.g.

    HOLLOW_STATE_DIR=/tmp/kc KEYCLOAK_PORT=8280 keycloak-dev &
    HOLLOW_KC_TEST_URL=http://localhost:8280 uv run pytest tests/identity/test_live_keycloak.py -s

Uses the dev realm (alice/bob..., password "password"; dev client secrets). Prints only
non-secret decoded claims (never raw tokens).
"""

from __future__ import annotations

import base64
import json
import os

import httpx
import pytest

from hollow.core.types import (
    CredentialUnavailable,
    IdentityMode,
    McpServerSpec,
    Principal,
    RequestContext,
)
from hollow.identity import (
    ActorSigner,
    KeycloakCredentialBroker,
    load_identity_config,
    verify_attestation,
)

BASE = os.environ.get("HOLLOW_KC_TEST_URL")
pytestmark = pytest.mark.skipif(not BASE, reason="HOLLOW_KC_TEST_URL not set")


def claims(tok: str) -> dict:
    p = tok.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))


def show(label: str, c: dict) -> None:
    keys = ("sub", "preferred_username", "aud", "azp", "act", "exp", "jti")
    print(
        f"\n[{label}]",
        {k: c.get(k) for k in keys},
        "roles:",
        c.get("realm_access", {}).get("roles"),
    )


@pytest.fixture
async def setup():
    cfg = load_identity_config({"issuer": f"{BASE}/realms/hollow"})
    async with httpx.AsyncClient() as h:
        r = await h.post(
            cfg.token_url,
            data={
                "grant_type": "password",
                "client_id": "hollow-dev-cli",
                "username": "bob",
                "password": "password",
            },
        )
        user_token = r.json()["access_token"]
    b = KeycloakCredentialBroker(cfg, signer=ActorSigner.generate(cfg.attestation))
    yield b, user_token, claims(user_token)
    await b.aclose()


SERVER = dict(name="tickets", url="http://x", audience="tickets-mcp")


def ctx(sub, **extra):
    return RequestContext("s1", "r1", Principal(sub), "hi", extra=extra)


async def test_user_mode(setup):
    b, ut, uc = setup
    c = await b.credential_for(
        server=McpServerSpec(identity=IdentityMode.USER, **SERVER),
        tool="whoami",
        request=ctx(uc["sub"], user_token=ut),
    )
    cl = claims(c.token)
    show("user", cl)
    assert cl["sub"] == uc["sub"] and cl["aud"] == "tickets-mcp"
    assert cl["azp"] == "hollow-runtime" and "senior" in cl["realm_access"]["roles"]


async def test_user_mode_bad_token_waits(setup):
    b, _, uc = setup
    with pytest.raises(CredentialUnavailable) as e:
        await b.credential_for(
            server=McpServerSpec(identity=IdentityMode.USER, **SERVER),
            tool="t",
            request=ctx(uc["sub"], user_token="not.a.token"),
        )
    assert e.value.wait_for_user
    print("\n[bad token problem]", e.value.problem.to_dict())


async def test_agent_mode(setup):
    b, _, uc = setup
    c = await b.credential_for(
        server=McpServerSpec(identity=IdentityMode.AGENT, **SERVER),
        tool="close",
        request=ctx(uc["sub"]),
    )
    cl = claims(c.token)
    show("agent", cl)
    assert cl["azp"] == "hollow-agent" and "tickets-mcp" in cl["aud"]


async def test_agent_for_user_mode(setup):
    b, _, uc = setup
    c = await b.credential_for(
        server=McpServerSpec(identity=IdentityMode.AGENT_FOR_USER, **SERVER),
        tool="create",
        request=ctx(uc["sub"], approval_ids=["ap-1"]),
    )
    show("agent_for_user: keycloak token", claims(c.token))
    att = verify_attestation(c.headers["X-Hollow-Actor"], b.signer.jwks(), audience="tickets-mcp")
    show("agent_for_user: attestation", att)
    assert att["sub"] == uc["sub"] and att["act"]["sub"] == "hollow-agent"
    assert claims(c.token)["azp"] == "hollow-agent"
