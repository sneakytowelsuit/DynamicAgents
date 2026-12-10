"""Bearer-JWT validation against Keycloak JWKS (or a dev header) -> Principal."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import jwt
from fastapi import HTTPException, Request

from hollow.core.types import Principal, RoleHierarchy

JwksFetcher = Callable[[], Awaitable[dict[str, Any]]]
API_CLIENT = "hollow-api"


@dataclass(frozen=True)
class AuthSettings:
    mode: str = "oidc"  # "oidc" | "dev"
    issuer: str = "http://localhost:8180/realms/hollow"
    audience: str = "hollow-api"
    jwks_url: str | None = None
    allow_dev: bool = False
    jwks_min_refresh_s: float = 10.0
    leeway_s: float = 5.0
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> AuthSettings:
        env = os.environ
        return cls(
            mode=env.get("AUTH_MODE", "oidc").lower(),
            issuer=env.get("HOLLOW_OIDC_ISSUER", cls.issuer),
            audience=env.get("HOLLOW_OIDC_AUDIENCE", cls.audience),
            jwks_url=env.get("HOLLOW_OIDC_JWKS_URL"),
            allow_dev=env.get("HOLLOW_ALLOW_DEV_AUTH") == "1",
        )

    @property
    def effective_jwks_url(self) -> str:
        return self.jwks_url or f"{self.issuer.rstrip('/')}/protocol/openid-connect/certs"


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(401, detail, headers={"WWW-Authenticate": "Bearer"})


def principal_from_claims(claims: dict[str, Any], hierarchy: RoleHierarchy) -> Principal:
    roles: set[str] = set((claims.get("realm_access") or {}).get("roles") or [])
    client = (claims.get("resource_access") or {}).get(API_CLIENT) or {}
    roles |= set(client.get("roles") or [])
    name = claims.get("preferred_username") or claims.get("name")
    return Principal(
        subject=str(claims["sub"]),
        name=name,
        email=claims.get("email"),
        roles=hierarchy.expand(roles),
        claims=claims,
    )


class Authenticator:
    def __init__(
        self,
        settings: AuthSettings,
        hierarchy: RoleHierarchy,
        jwks_fetcher: JwksFetcher | None = None,
    ):
        if settings.mode == "dev" and not settings.allow_dev:
            raise RuntimeError(
                "AUTH_MODE=dev accepts forged identities; refusing to start without "
                "HOLLOW_ALLOW_DEV_AUTH=1"
            )
        if settings.mode not in ("dev", "oidc"):
            raise RuntimeError(f"unknown AUTH_MODE {settings.mode!r}")
        self.settings = settings
        self.hierarchy = hierarchy
        self._fetch = jwks_fetcher or self._http_fetch
        self._keys: dict[str, Any] = {}
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def _http_fetch(self) -> dict[str, Any]:
        import httpx

        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(self.settings.effective_jwks_url)
            r.raise_for_status()
            return r.json()

    async def _key(self, kid: str) -> Any:
        if kid in self._keys:
            return self._keys[kid]
        async with self._lock:
            if kid in self._keys:
                return self._keys[kid]
            # unknown kid: refresh (rate limited so a bad token can't hammer Keycloak)
            if time.monotonic() - self._fetched_at >= self.settings.jwks_min_refresh_s:
                try:
                    jwks = await self._fetch()
                except Exception as e:
                    raise HTTPException(503, f"cannot fetch JWKS: {type(e).__name__}") from e
                self._fetched_at = time.monotonic()
                self._keys = {
                    k["kid"]: jwt.PyJWK(k).key
                    for k in jwks.get("keys", [])
                    if k.get("kid") and k.get("use", "sig") == "sig"
                }
            if kid not in self._keys:
                raise _unauthorized("unknown signing key")
            return self._keys[kid]

    async def authenticate(self, request: Request) -> Principal:
        if self.settings.mode == "dev":
            return self._dev(request)
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise _unauthorized("missing bearer token")
        return await self.validate_token(token.strip())

    async def validate_token(self, token: str) -> Principal:
        try:
            kid = jwt.get_unverified_header(token).get("kid")
            if not kid:
                raise _unauthorized("token has no kid")
            key = await self._key(kid)
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.settings.audience,
                issuer=self.settings.issuer,
                leeway=self.settings.leeway_s,
                options={"require": ["exp", "iss", "sub"]},
            )
        except jwt.PyJWTError as e:
            raise _unauthorized(f"invalid token: {e}") from e
        return principal_from_claims(claims, self.hierarchy)

    def _dev(self, request: Request) -> Principal:
        raw = request.headers.get("x-dev-user")
        if not raw:
            raise _unauthorized("missing X-Dev-User")
        name, _, roles = raw.partition(";")
        name = name.strip()
        if not name:
            raise _unauthorized("empty X-Dev-User name")
        held = {r.strip() for r in roles.split(",") if r.strip()}
        return Principal(
            subject=name,
            name=name,
            email=f"{name}@dev.local",
            roles=self.hierarchy.expand(held),
        )
