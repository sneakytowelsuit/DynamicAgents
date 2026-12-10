"""Locally signed JWTs + a mocked JWKS for the tickets server."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from starlette.testclient import TestClient

from hollow.identity.attestation import ActorSigner
from hollow_demo.tickets.auth import Settings, Verifier
from hollow_demo.tickets.db import TicketDB
from hollow_demo.tickets.server import create_app

ISS = "http://localhost:8180/realms/hollow"


class Signer:
    def __init__(self, kid: str):
        self.kid = kid
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def jwks(self) -> dict[str, Any]:
        jwk = RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        return {"keys": [{**jwk, "kid": self.kid, "use": "sig", "alg": "RS256"}]}

    def sign(self, claims: dict[str, Any], *, ttl: int = 300) -> str:
        now = int(time.time())
        body = {"iat": now, "exp": now + ttl, "jti": uuid.uuid4().hex, **claims}
        return jwt.encode(body, self.key, algorithm="RS256", headers={"kid": self.kid})


@pytest.fixture(scope="session")
def kc() -> Signer:
    return Signer("kc-1")


@pytest.fixture(scope="session")
def hollow_signer() -> ActorSigner:
    # The REAL signer hollow's identity broker uses (ES256, iss hollow-runtime, aud = server
    # audience), so these tests pin the contract between hollow.identity and the tickets server.
    return ActorSigner.generate()


@dataclass
class Desk:
    client: TestClient
    db: TicketDB
    kc: Signer
    hollow: ActorSigner
    _n: int = 0

    def user_token(self, sub: str = "alice-id", **extra: Any) -> str:
        return self.kc.sign(
            {"iss": ISS, "sub": sub, "aud": ["tickets-mcp"], "azp": "hollow-runtime",
             "preferred_username": "alice", **extra}
        )  # fmt: skip

    def agent_token(self, **extra: Any) -> str:
        return self.kc.sign(
            {"iss": ISS, "sub": "sa-agent", "aud": "tickets-mcp", "azp": "hollow-agent", **extra}
        )

    def attestation(self, sub: str, approvals: list[str] | None = None) -> str:
        token, _jti, _exp = self.hollow.sign(
            user_sub=sub, agent_id="hollow-agent", audience="tickets-mcp",
            approvals=approvals or [],
        )  # fmt: skip
        return token

    def call(
        self, tool: str, args: dict[str, Any] | None = None, token: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        self._n += 1
        h = {"Accept": "application/json, text/event-stream", **(headers or {})}
        if token:
            h["Authorization"] = f"Bearer {token}"
        r = self.client.post(
            "/mcp",
            headers=h,
            json={"jsonrpc": "2.0", "id": self._n, "method": "tools/call",
                  "params": {"name": tool, "arguments": args or {}}},
        )  # fmt: skip
        return {"http": r.status_code, "json": r.json() if r.content else None}


def result(resp: dict[str, Any]) -> dict[str, Any]:
    """The tool result dict from a tools/call response."""
    assert resp["http"] == 200, resp
    r = resp["json"]["result"]
    return r  # type: ignore[no-any-return]


@pytest.fixture
def desk(kc: Signer, hollow_signer: ActorSigner) -> Iterator[Desk]:
    async def kc_jwks() -> dict[str, Any]:
        return kc.jwks()

    async def hollow_jwks() -> dict[str, Any]:
        return hollow_signer.jwks()

    s = Settings(issuer=ISS, jwks_url="http://kc/certs", actor_jwks_url="http://hollow/jwks")
    db = TicketDB(":memory:")
    app = create_app(s, db, Verifier(s, kc_jwks, hollow_jwks), records_public=False)
    with TestClient(app) as c:
        yield Desk(c, db, kc, hollow_signer)


Caller = Callable[..., dict[str, Any]]
