"""Actor attestation: hollow-signed proof of "agent X acts for user Y with approvals Z".

WHY: Keycloak 26.8's native delegation (RFC 8693 `act`) is a preview feature that needs an
interactive consent login per user session and fine-grained admin permissions (see
docs/identity.md), so for `agent_for_user` hollow signs its own short-lived JWT instead.
The downstream server validates TWO things: the Keycloak access token (agent identity,
`aud` = the server) and this attestation (verified against the runtime's JWKS), and trusts
`sub`/`act`/`approvals` only from the attestation.

Claims: iss, sub (the user), act={"sub": <agent client id>}, aud (the server audience),
approvals=[ids], session_id, iat, exp (short), jti.

Key: ES256 (P-256). Source order: env HOLLOW_ACTOR_KEY (PEM text) -> key_file (generated on
first use for dev; mode 0600). The JWKS is public-key-only.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from hollow.identity.config import AttestationConfig

log = logging.getLogger(__name__)
JWKS_PATH = "/.well-known/hollow-jwks.json"


class ActorSigner:
    def __init__(self, private_key: ec.EllipticCurvePrivateKey, cfg: AttestationConfig):
        self._key = private_key
        self.cfg = cfg
        pub = private_key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        digest = hashes.Hash(hashes.SHA256())
        digest.update(pub)
        self.kid = digest.finalize().hex()[:16]  # stable key id derived from the public key

    # -- construction -------------------------------------------------------------
    @classmethod
    def from_config(cls, cfg: AttestationConfig, *, env: MutableMapping[str, str] | None = None):
        env = os.environ if env is None else env
        pem = env.get(cfg.key_env)
        if pem:
            key = serialization.load_pem_private_key(pem.encode(), password=None)
        else:
            path = Path(cfg.key_file)
            if path.exists():
                if path.stat().st_mode & 0o077:  # key files are owner-only, whatever they were
                    log.warning(
                        "actor key file %s was group/other accessible; tightening to 0600", path
                    )
                    path.chmod(0o600)
                key = serialization.load_pem_private_key(path.read_bytes(), password=None)
            else:  # dev convenience: generate once, keep across restarts
                key = ec.generate_private_key(ec.SECP256R1())
                path.parent.mkdir(parents=True, exist_ok=True)
                with contextlib.suppress(OSError):
                    path.parent.chmod(0o700)
                pem = key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
                # Created 0600 from the start (no window where it is readable by others).
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(pem)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise ValueError("actor key must be an EC (P-256) private key")
        return cls(key, cfg)

    @classmethod
    def generate(cls, cfg: AttestationConfig | None = None) -> ActorSigner:
        return cls(ec.generate_private_key(ec.SECP256R1()), cfg or AttestationConfig())

    # -- signing ------------------------------------------------------------------
    def sign(
        self,
        *,
        user_sub: str,
        agent_id: str,
        audience: str,
        approvals: list[str] | tuple[str, ...] = (),
        session_id: str | None = None,
        now: float | None = None,
    ) -> tuple[str, str, float]:
        """Returns (jwt, jti, exp)."""
        iat = int(now if now is not None else time.time())
        exp = iat + self.cfg.ttl_s
        jti = uuid.uuid4().hex
        claims: dict[str, Any] = {
            "iss": self.cfg.issuer,
            "sub": user_sub,
            "act": {"sub": agent_id},
            "aud": audience,
            "approvals": list(approvals),
            "iat": iat,
            "exp": exp,
            "jti": jti,
        }
        if session_id:
            claims["session_id"] = session_id
        token = jwt.encode(
            claims, self._key, algorithm=self.cfg.alg, headers={"kid": self.kid, "typ": "JWT"}
        )
        return token, jti, float(exp)

    # -- publishing ---------------------------------------------------------------
    def jwks(self) -> dict[str, Any]:
        jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(self._key.public_key()))
        jwk.update(kid=self.kid, use="sig", alg=self.cfg.alg)
        return {"keys": [jwk]}


def verify_attestation(
    token: str, jwks: dict[str, Any], *, audience: str, issuer: str = "hollow-runtime"
) -> dict[str, Any]:
    """What a downstream server does. Raises jwt.PyJWTError on any problem."""
    kid = jwt.get_unverified_header(token).get("kid")
    for k in jwks.get("keys", []):
        if k.get("kid") == kid:
            key = jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(k))
            return jwt.decode(
                token,
                key,
                algorithms=["ES256"],
                audience=audience,
                issuer=issuer,
                options={"require": ["exp", "iat", "sub", "aud", "jti", "iss"]},
            )
    raise jwt.InvalidKeyError(f"no JWKS key with kid={kid!r}")


def jwks_app(signer: ActorSigner) -> Callable[..., Awaitable[None]]:
    """Tiny ASGI app serving the JWKS. Mount it so that GET <mount>/.well-known/hollow-jwks.json
    works (e.g. Starlette `app.mount("/", jwks_app(signer))` is too greedy; better add a route
    or `app.mount("/.well-known", jwks_app(signer))` - it answers for any path ending in
    `hollow-jwks.json`). Plain ASGI so it has no web-framework dependency."""

    async def app(scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http":
            return
        ok = scope["method"] == "GET" and scope["path"].endswith("hollow-jwks.json")
        body = json.dumps(signer.jwks() if ok else {"error": "not found"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 200 if ok else 404,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"cache-control", b"public, max-age=300"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    return app
