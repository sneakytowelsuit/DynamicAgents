"""Broker unit tests against a mocked Keycloak token endpoint (httpx.MockTransport)."""

from __future__ import annotations

import base64
import json
import time
import urllib.parse

import httpx
import pytest
from pydantic import ValidationError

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
    StaticCredentialBroker,
    load_identity_config,
    verify_attestation,
)

ISS = "http://kc.test/realms/hollow"


def jwt_like(**claims) -> str:
    def b(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    return f"{b({'alg': 'none'})}.{b(claims)}.sig"


class FakeKeycloak:
    def __init__(self):
        self.now = time.time()
        self.requests: list[dict] = []
        self.fail: dict | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        form = dict(urllib.parse.parse_qsl(request.content.decode()))
        auth = request.headers["authorization"]
        form["_auth"] = base64.b64decode(auth.split()[1]).decode()
        self.requests.append(form)
        if self.fail:
            return httpx.Response(self.fail.pop("status", 400), json=self.fail)
        n = len(self.requests)
        if form["grant_type"] == "client_credentials":
            claims = {"sub": "agent-sa-id", "azp": "hollow-agent", "aud": ["tickets-mcp"]}
        else:
            claims = {"sub": "user-123", "azp": "hollow-runtime", "aud": form.get("audience")}
        claims.update(exp=self.now + 300, jti=f"jti-{n}")
        return httpx.Response(200, json={"access_token": jwt_like(**claims), "expires_in": 300})


@pytest.fixture
def kc():
    return FakeKeycloak()


@pytest.fixture
def broker(kc):
    cfg = load_identity_config({"issuer": ISS})
    client = httpx.AsyncClient(transport=httpx.MockTransport(kc.handler))
    return KeycloakCredentialBroker(
        cfg, signer=ActorSigner.generate(cfg.attestation), client=client, clock=lambda: kc.now
    )


def spec(mode: IdentityMode, **kw) -> McpServerSpec:
    return McpServerSpec(
        name="tickets", url="http://x/mcp", identity=mode, audience="tickets-mcp", **kw
    )


def ctx(**extra) -> RequestContext:
    return RequestContext("s1", "r1", Principal("user-123"), "hi", extra=dict(extra))


async def test_user_mode_exchanges_token(broker, kc):
    c = await broker.credential_for(
        server=spec(IdentityMode.USER, scopes=("profile",)),
        tool="whoami",
        request=ctx(user_token="UT"),
    )
    f = kc.requests[0]
    assert f["grant_type"].endswith("token-exchange") and f["subject_token"] == "UT"
    assert f["audience"] == "tickets-mcp" and f["scope"] == "profile"
    assert f["_auth"].startswith("hollow-runtime:")
    assert (c.mode, c.subject, c.actor, c.jti) == (IdentityMode.USER, "user-123", None, "jti-1")
    assert c.expires_at == kc.now + 300


async def test_user_mode_without_user_token_waits(broker, kc):
    with pytest.raises(CredentialUnavailable) as e:
        await broker.credential_for(server=spec(IdentityMode.USER), tool="t", request=ctx())
    assert e.value.wait_for_user is True
    assert e.value.problem.type.endswith("waiting-for-user")
    assert kc.requests == []


async def test_user_mode_exchange_failure_waits_for_user(broker, kc):
    kc.fail = {"error": "invalid_token", "error_description": "Token is not active"}
    with pytest.raises(CredentialUnavailable) as e:
        await broker.credential_for(
            server=spec(IdentityMode.USER), tool="t", request=ctx(user_token="OLD")
        )
    assert e.value.wait_for_user
    assert "invalid_token" in e.value.problem.detail
    assert "OLD" not in json.dumps(e.value.problem.to_dict())


async def test_agent_mode(broker, kc):
    c = await broker.credential_for(server=spec(IdentityMode.AGENT), tool="t", request=ctx())
    assert kc.requests[0]["grant_type"] == "client_credentials"
    assert kc.requests[0]["_auth"].startswith("hollow-agent:")
    assert (c.subject, c.actor) == ("agent-sa-id", "hollow-agent")


async def test_agent_failure_is_credential_unavailable(broker, kc):
    kc.fail = {"error": "unauthorized_client", "status": 401}
    with pytest.raises(CredentialUnavailable) as e:
        await broker.credential_for(server=spec(IdentityMode.AGENT), tool="t", request=ctx())
    assert not e.value.wait_for_user
    assert e.value.problem.type.endswith("credential-unavailable")


async def test_agent_for_user_attestation_roundtrip(broker, kc):
    c = await broker.credential_for(
        server=spec(IdentityMode.AGENT_FOR_USER),
        tool="create_ticket",
        request=ctx(approval_ids=["ap2", "ap1"]),
    )
    assert (c.subject, c.actor) == ("user-123", "hollow-agent")
    att = c.headers["X-Hollow-Actor"]
    claims = verify_attestation(att, broker.signer.jwks(), audience="tickets-mcp")
    assert claims["sub"] == "user-123" and claims["act"] == {"sub": "hollow-agent"}
    assert claims["approvals"] == ["ap1", "ap2"] and claims["session_id"] == "s1"
    assert c.jti == claims["jti"]
    assert abs(c.expires_at - (kc.now + 120)) <= 1  # attestation ttl < agent token ttl
    # works without a user_token (approver resumed the session)
    assert "user_token" not in ctx().extra


async def test_attestation_wrong_audience_or_key_rejected(broker):
    import jwt as pyjwt

    c = await broker.credential_for(
        server=spec(IdentityMode.AGENT_FOR_USER), tool="t", request=ctx()
    )
    att = c.headers["X-Hollow-Actor"]
    with pytest.raises(pyjwt.PyJWTError):
        verify_attestation(att, broker.signer.jwks(), audience="other")
    with pytest.raises(pyjwt.PyJWTError):
        verify_attestation(att, ActorSigner.generate().jwks(), audience="tickets-mcp")


async def test_caching_and_expiry(broker, kc):
    s, r = spec(IdentityMode.USER), ctx(user_token="UT")
    a = await broker.credential_for(server=s, tool="t", request=r)
    b = await broker.credential_for(server=s, tool="other_tool", request=r)
    assert a is b and len(kc.requests) == 1
    kc.now += 269  # 1s before the 30s skew window
    assert (await broker.credential_for(server=s, tool="t", request=r)) is a
    kc.now += 2  # inside the skew window -> refresh
    c = await broker.credential_for(server=s, tool="t", request=r)
    assert c is not a and len(kc.requests) == 2


async def test_cache_is_per_session_and_approvals(broker, kc):
    s = spec(IdentityMode.AGENT_FOR_USER)
    await broker.credential_for(server=s, tool="t", request=ctx(approval_ids=["a"]))
    await broker.credential_for(server=s, tool="t", request=ctx(approval_ids=["a"]))
    assert len(kc.requests) == 1
    await broker.credential_for(server=s, tool="t", request=ctx(approval_ids=["a", "b"]))
    assert len(kc.requests) == 2
    other = RequestContext("s2", "r", Principal("user-123"), "", extra={"approval_ids": ["a"]})
    await broker.credential_for(server=s, tool="t", request=other)
    assert len(kc.requests) == 3


async def test_per_tool_mode_override(broker, kc):
    s = spec(IdentityMode.USER, tool_identity={"close": IdentityMode.AGENT})
    c = await broker.credential_for(server=s, tool="close", request=ctx())
    assert c.mode is IdentityMode.AGENT


async def test_user_connected_not_implemented(broker):
    with pytest.raises(CredentialUnavailable) as e:
        await broker.credential_for(
            server=spec(IdentityMode.USER_CONNECTED), tool="t", request=ctx(user_token="x")
        )
    assert e.value.problem.extensions["reason"] == "not-implemented"
    assert not e.value.wait_for_user


async def test_unreachable_endpoint(kc):
    def boom(request):
        raise httpx.ConnectError("nope")

    cfg = load_identity_config({"issuer": ISS})
    b = KeycloakCredentialBroker(cfg, client=httpx.AsyncClient(transport=httpx.MockTransport(boom)))
    with pytest.raises(CredentialUnavailable) as e:
        await b.credential_for(server=spec(IdentityMode.AGENT), tool="t", request=ctx())
    assert e.value.problem.extensions["retryable"] is True


async def test_static_broker():
    b = StaticCredentialBroker()
    with pytest.raises(CredentialUnavailable) as e:
        await b.credential_for(server=spec(IdentityMode.USER), tool="t", request=ctx())
    assert e.value.wait_for_user
    c = await b.credential_for(
        server=spec(IdentityMode.USER), tool="t", request=ctx(user_token="u")
    )
    assert c.token == "static-user" and c.subject == "user-123"


def test_config_secrets(monkeypatch):
    cfg = load_identity_config({"issuer": ISS})
    assert cfg.token_url == ISS + "/protocol/openid-connect/token"
    monkeypatch.setenv("HOLLOW_RUNTIME_CLIENT_SECRET", "s3")
    assert cfg.runtime_secret() == "s3"
    monkeypatch.delenv("HOLLOW_AGENT_CLIENT_SECRET", raising=False)
    strict = load_identity_config({"issuer": ISS, "allow_dev_secrets": False})
    with pytest.raises(ValueError):
        strict.agent_secret()
    with pytest.raises(ValidationError):
        load_identity_config({"issuer": ISS, "bogus": 1})
