from __future__ import annotations

import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from hollow.adapters.claude_sdk.profile import CLAUDE_PROFILE
from hollow.core.config import HollowConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import RoleHierarchy
from hollow.host import AgentHost
from hollow.server.app import create_app
from hollow.server.auth import Authenticator, AuthSettings

from .conftest import make_stores

ISS, AUD = "http://kc.test/realms/hollow", "hollow-api"


def make_key(kid: str):
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(priv.public_key()))
    jwk.update(kid=kid, use="sig", alg="RS256")
    return priv, jwk


def token(priv, kid="k1", **over):
    claims = {
        "sub": "u-1",
        "preferred_username": "dave",
        "email": "dave@x.test",
        "iss": ISS,
        "aud": AUD,
        "exp": int(time.time()) + 300,
        "realm_access": {"roles": ["director", "dba"]},
        "resource_access": {"hollow-api": {"roles": ["oncall"]}, "other": {"roles": ["nope"]}},
    }
    claims.update(over)
    return jwt.encode(claims, priv, algorithm="RS256", headers={"kid": kid})


class Jwks:
    def __init__(self, *keys):
        self.keys = list(keys)
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        return {"keys": self.keys}


def auth(jwks):
    s = AuthSettings(mode="oidc", issuer=ISS, audience=AUD, jwks_min_refresh_s=0)
    return Authenticator(s, RoleHierarchy(), jwks)


async def test_valid_token_maps_principal():
    priv, jwk = make_key("k1")
    jwks = Jwks(jwk)
    a = auth(jwks)
    p = await a.validate_token(token(priv))
    await a.validate_token(token(priv))
    assert jwks.calls == 1  # cached
    assert (p.subject, p.name, p.email) == ("u-1", "dave", "dave@x.test")
    assert {"oncall", "dba", "director", "manager", "senior", "user"} == set(p.roles)


async def test_unknown_kid_refreshes_then_rejects():
    priv1, jwk1 = make_key("k1")
    priv2, jwk2 = make_key("k2")
    jwks = Jwks(jwk1)
    a = auth(jwks)
    await a.validate_token(token(priv1))
    jwks.keys.append(jwk2)  # key rotation
    await a.validate_token(token(priv2, kid="k2"))
    assert jwks.calls == 2
    with pytest.raises(HTTPException) as e:
        await a.validate_token(token(priv2, kid="ghost"))
    assert e.value.status_code == 401


@pytest.mark.parametrize(
    "over",
    [{"exp": 1}, {"aud": "someone-else"}, {"iss": "http://evil/realms/x"}],
)
async def test_bad_claims_rejected(over):
    priv, jwk = make_key("k1")
    with pytest.raises(HTTPException) as e:
        await auth(Jwks(jwk)).validate_token(token(priv, **over))
    assert e.value.status_code == 401


async def test_wrong_signature_rejected():
    _, jwk = make_key("k1")
    other, _ = make_key("k1")
    with pytest.raises(HTTPException):
        await auth(Jwks(jwk)).validate_token(token(other))


class _Adapter:
    name = "stub"
    profile = CLAUDE_PROFILE


def test_me_endpoint_with_bearer(tmp_path):
    priv, jwk = make_key("k1")
    config = HollowConfig(workspace_root=tmp_path)
    stores = make_stores()
    engine = GateEngine(GateRegistry(), stores.approvals)
    host = AgentHost(config, stores, engine, None, _Adapter(), sources=[])  # type: ignore[arg-type]
    app = create_app(host=host, authenticator=auth(Jwks(jwk)))
    c = TestClient(app)
    assert c.get("/api/me").status_code == 401
    assert c.get("/api/me", headers={"Authorization": "Bearer junk"}).status_code == 401
    r = c.get("/api/me", headers={"Authorization": f"Bearer {token(priv)}"})
    assert r.status_code == 200 and r.json()["level"] == "director"


def test_dev_mode_refuses_without_opt_in(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.delenv("HOLLOW_ALLOW_DEV_AUTH", raising=False)
    with pytest.raises(RuntimeError):
        Authenticator(AuthSettings.from_env(), RoleHierarchy())
