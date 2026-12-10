"""JWT validation for the tickets server: RS256 via JWKS, issuer + audience pinned.

Two inputs establish identity:
* the access token (`Authorization: Bearer`): `sub`, `azp`, `aud`, optionally `act` (delegation);
* an optional hollow-signed actor attestation (`X-Hollow-Actor`), the fallback for
  `agent_for_user` when the IdP can't mint `act`. It is only honoured when it is signed by a key in
  the configured actor JWKS, issued by `hollow`, and its `sub` equals the access token's `sub`
  (an attestation can't be replayed to speak for a different user).
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import jwt

JwksFetcher = Callable[[], Awaitable[dict[str, Any]]]


class AuthError(Exception):
    """Authentication failed; `str(e)` is safe to show the caller."""


@dataclass(frozen=True)
class Settings:
    issuer: str = "http://localhost:8180/realms/hollow"
    audience: str = "tickets-mcp"
    jwks_url: str | None = None
    actor_jwks_url: str | None = None
    actor_issuer: str = "hollow-runtime"  # hollow.identity AttestationConfig.issuer default
    agent_client: str = "hollow-agent"  # the azp that may bulk-close
    leeway_s: float = 5.0
    jwks_min_refresh_s: float = 10.0

    @classmethod
    def from_env(cls) -> Settings:
        e = os.environ
        d = cls()
        return cls(
            issuer=e.get("HOLLOW_OIDC_ISSUER", d.issuer),
            audience=e.get("TICKETS_AUDIENCE", d.audience),
            jwks_url=e.get("HOLLOW_OIDC_JWKS_URL"),
            actor_jwks_url=e.get("TICKETS_ACTOR_JWKS_URL") or None,
            actor_issuer=e.get("TICKETS_ACTOR_ISSUER", d.actor_issuer),
            agent_client=e.get("TICKETS_AGENT_CLIENT", d.agent_client),
        )

    @property
    def effective_jwks_url(self) -> str:
        return self.jwks_url or f"{self.issuer.rstrip('/')}/protocol/openid-connect/certs"


@dataclass(frozen=True)
class Identity:
    """Exactly what the server saw. Mirrors the `attribution` block of every tool result."""

    sub: str
    preferred_username: str | None = None
    azp: str | None = None
    aud: tuple[str, ...] = ()
    jti: str | None = None
    act: dict[str, Any] | None = None  # from the access token itself
    act_source: str | None = None  # "token" | "attestation" | None
    approvals: tuple[str, ...] = ()  # from a verified attestation
    attested: bool = False

    @property
    def actor(self) -> str | None:
        return str(self.act["sub"]) if self.act and self.act.get("sub") else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "sub": self.sub,
            "preferred_username": self.preferred_username,
            "azp": self.azp,
            "aud": list(self.aud),
            "jti": self.jti,
            "act": self.act,
            "act_source": self.act_source,
            "approvals": list(self.approvals),
            "attestation_verified": self.attested,
        }


@dataclass
class _KeySet:
    url_fn: Callable[[], str]
    fetcher: JwksFetcher | None
    min_refresh_s: float
    keys: dict[str, Any] = field(default_factory=dict)
    fetched_at: float = -1e9
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def key(self, kid: str) -> Any:
        if kid in self.keys:
            return self.keys[kid]
        async with self.lock:
            if kid not in self.keys and time.monotonic() - self.fetched_at >= self.min_refresh_s:
                try:
                    jwks = await (self.fetcher or self._http)()
                except Exception as e:
                    raise AuthError(f"cannot fetch JWKS ({type(e).__name__})") from e
                self.fetched_at = time.monotonic()
                self.keys = {
                    k["kid"]: jwt.PyJWK(k).key
                    for k in jwks.get("keys", [])
                    if k.get("kid") and k.get("use", "sig") == "sig"
                }
            if kid not in self.keys:
                raise AuthError("unknown signing key")
            return self.keys[kid]

    async def _http(self) -> dict[str, Any]:
        import httpx

        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(self.url_fn())
            r.raise_for_status()
            return r.json()  # type: ignore[no-any-return]


class Verifier:
    def __init__(
        self,
        settings: Settings,
        jwks_fetcher: JwksFetcher | None = None,
        actor_jwks_fetcher: JwksFetcher | None = None,
    ):
        self.settings = settings
        self._access = _KeySet(
            lambda: settings.effective_jwks_url, jwks_fetcher, settings.jwks_min_refresh_s
        )
        self._actor = _KeySet(
            lambda: settings.actor_jwks_url or "", actor_jwks_fetcher, settings.jwks_min_refresh_s
        )

    async def _decode(
        self,
        ks: _KeySet,
        token: str,
        *,
        issuer: str,
        audience: str | None,
        what: str,
        algorithms: tuple[str, ...] = ("RS256",),
    ) -> dict[str, Any]:
        # Allow-list per token kind: Keycloak access tokens are RS256; hollow's actor
        # attestations are ES256 (hollow.identity ActorSigner). Never accept "none"/HS*.
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") not in algorithms or not header.get("kid"):
                raise AuthError(f"{what}: one of {list(algorithms)} with a kid is required")
            key = await ks.key(header["kid"])
            return jwt.decode(  # type: ignore[no-any-return]
                token,
                key,
                algorithms=list(algorithms),
                issuer=issuer,
                audience=audience,
                leeway=self.settings.leeway_s,
                options={
                    "require": ["exp", "sub", "iss"],
                    "verify_aud": audience is not None,
                },
            )
        except jwt.InvalidAudienceError:
            raise AuthError(f"{what}: wrong audience (need {audience!r})") from None
        except jwt.ExpiredSignatureError:
            raise AuthError(f"{what}: expired") from None
        except jwt.PyJWTError as e:
            raise AuthError(f"{what}: invalid ({type(e).__name__})") from None

    async def identity(self, headers: Any) -> Identity:
        """`headers` is any case-insensitive mapping (starlette Headers)."""
        scheme, _, token = (headers.get("authorization") or "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise AuthError("missing bearer token")
        s = self.settings
        claims = await self._decode(
            self._access, token.strip(), issuer=s.issuer, audience=s.audience, what="access token"
        )
        aud = claims.get("aud", [])
        act = claims.get("act") if isinstance(claims.get("act"), dict) else None
        ident = Identity(
            sub=str(claims["sub"]),
            preferred_username=claims.get("preferred_username"),
            azp=claims.get("azp"),
            aud=(aud,) if isinstance(aud, str) else tuple(aud),
            jti=claims.get("jti"),
            act=act,
            act_source="token" if act else None,
        )
        att = headers.get("x-hollow-actor")
        if att and (s.actor_jwks_url or self._actor.fetcher):
            # The attestation is minted for this server's audience; checking it stops an
            # attestation issued for another downstream server being replayed here.
            a = await self._decode(
                self._actor,
                att,
                issuer=s.actor_issuer,
                audience=s.audience,
                what="actor attestation",
                algorithms=("ES256", "RS256"),
            )
            a_act = a.get("act") if isinstance(a.get("act"), dict) else None
            a_actor = str(a_act["sub"]) if a_act and a_act.get("sub") else None
            approvals = tuple(str(x) for x in (a.get("approvals") or []))
            if ident.azp == s.agent_client and a_actor == s.agent_client:
                # Delegation fallback (agent_for_user): the trusted AGENT presents its own
                # client-credentials token plus hollow's signed attestation naming the user.
                # Only the configured agent client may do this, and only when the attestation's
                # actor IS that agent; then the user becomes the subject and the agent the actor.
                ident = Identity(
                    sub=str(a["sub"]),
                    preferred_username=None,
                    azp=ident.azp,
                    aud=ident.aud,
                    jti=ident.jti,
                    act=a_act,
                    act_source="attestation",
                    approvals=approvals,
                    attested=True,
                )
            elif str(a["sub"]) == ident.sub:
                # A token for the same subject plus an attestation: record the approvals; the
                # token's own `act` (if any) wins over the attestation's.
                ident = Identity(
                    **{
                        **ident.__dict__,
                        "approvals": approvals,
                        "attested": True,
                        **({} if act else {"act": a_act, "act_source": "attestation"}),
                    }
                )
            else:
                raise AuthError(
                    "actor attestation does not match the caller: it must name this token's "
                    "subject, or be presented by the agent client acting as its actor"
                )
        return ident
