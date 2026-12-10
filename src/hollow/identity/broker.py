"""Credential brokers: turn (server spec, identity mode, request) into a downstream token.

Modes (see docs/identity.md):
  USER            RFC 8693 token exchange of the user's access token (extra["user_token"]).
  AGENT_FOR_USER  agent client-credentials token + hollow-signed actor attestation header.
  AGENT           client_credentials for the hollow-agent service account.
  USER_CONNECTED  deferred -> CredentialUnavailable.

Keys read from RequestContext.extra:
  "user_token"    fresh user access token (None/absent when an approver resumed the session)
  "approval_ids"  list[str] of approvals that enable the current skill (for the attestation)

Tokens are never logged; error details contain only Keycloak's `error` code/description.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import httpx

from hollow.core.types import (
    Credential,
    CredentialUnavailable,
    IdentityMode,
    McpServerSpec,
    RequestContext,
)
from hollow.identity.attestation import ActorSigner
from hollow.identity.config import IdentityConfig
from hollow.identity.problems import credential_unavailable, waiting_for_user

TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"


def _claims(token: str) -> dict:
    """UNVERIFIED payload decode, only to read exp/jti/sub of a token we just received from
    the token endpoint over a direct connection (the IdP is the trust root here)."""
    try:
        p = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
    except Exception:
        return {}


def _audience(server: McpServerSpec) -> str:
    return server.audience or server.name


@dataclass
class _Entry:
    cred: Credential
    refresh_at: float


class KeycloakCredentialBroker:
    def __init__(
        self,
        config: IdentityConfig,
        *,
        signer: ActorSigner | None = None,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.cfg = config
        self.signer = signer
        self._client = client or httpx.AsyncClient(timeout=config.timeout_s)
        self._clock = clock
        self._cache: dict[tuple, _Entry] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- public API -----------------------------------------------------------------
    async def credential_for(
        self, *, server: McpServerSpec, tool: str, request: RequestContext
    ) -> Credential:
        mode = server.identity_for(tool)
        if mode is IdentityMode.USER_CONNECTED:
            raise CredentialUnavailable(
                credential_unavailable(
                    f"Identity mode 'user_connected' (third-party account) is not implemented "
                    f"(server '{server.name}', tool '{tool}').",
                    reason="not-implemented",
                )
            )
        user_token = request.extra.get("user_token")
        approvals = tuple(sorted(str(a) for a in request.extra.get("approval_ids") or ()))
        subject = request.principal.subject
        key: tuple = (request.session_id, server.name, mode.value, subject)
        if mode is IdentityMode.AGENT_FOR_USER:
            key += (approvals,)  # a new approval changes the attestation, so don't reuse
        hit = self._cache.get(key)
        now = self._clock()
        if hit and now < hit.refresh_at:
            return hit.cred
        if mode is IdentityMode.USER:
            if not user_token:
                raise CredentialUnavailable(
                    waiting_for_user(
                        "This tool acts as you, but no signed-in user is attached to this "
                        "request (the session was resumed by an approver)."
                    ),
                    wait_for_user=True,
                )
            cred = await self._user(server, str(user_token), subject)
        elif mode is IdentityMode.AGENT_FOR_USER:
            cred = await self._agent_for_user(server, subject, approvals, request.session_id)
        else:
            cred = await self._agent(server)
        self._cache[key] = _Entry(cred, self._refresh_at(cred))
        return cred

    # -- modes ----------------------------------------------------------------------
    async def _user(self, server: McpServerSpec, user_token: str, subject: str) -> Credential:
        form = {
            "grant_type": TOKEN_EXCHANGE,
            "subject_token": user_token,
            "subject_token_type": ACCESS_TOKEN_TYPE,
            "requested_token_type": ACCESS_TOKEN_TYPE,
            "audience": _audience(server),
        }
        if server.scopes:
            form["scope"] = " ".join(server.scopes)
        body = await self._post(
            form, self.cfg.runtime_client_id, self.cfg.runtime_secret(), user_mode=True
        )
        return self._credential(body, IdentityMode.USER, server, subject_fallback=subject)

    async def _agent(self, server: McpServerSpec) -> Credential:
        form = {"grant_type": "client_credentials"}
        if server.scopes:
            form["scope"] = " ".join(server.scopes)
        body = await self._post(form, self.cfg.agent_client_id, self.cfg.agent_secret())
        cred = self._credential(body, IdentityMode.AGENT, server)
        return cred

    async def _agent_for_user(
        self, server: McpServerSpec, user_sub: str, approvals: tuple[str, ...], session_id: str
    ) -> Credential:
        if self.signer is None:
            raise CredentialUnavailable(
                credential_unavailable(
                    "agent_for_user needs an actor signing key (identity.attestation) but none "
                    "is configured.",
                    reason="no-signer",
                )
            )
        agent = await self._agent(server)
        att, jti, att_exp = self.signer.sign(
            user_sub=user_sub,
            agent_id=self.cfg.agent_client_id,
            audience=_audience(server),
            approvals=approvals,
            session_id=session_id,
            now=self._clock(),
        )
        return Credential(
            token=agent.token,
            mode=IdentityMode.AGENT_FOR_USER,
            subject=user_sub,
            actor=self.cfg.agent_client_id,
            audience=_audience(server),
            expires_at=min(agent.expires_at or att_exp, att_exp),
            jti=jti,  # the attestation's jti: it is the record of who-for + approvals
            headers={self.cfg.attestation.header: att},
        )

    # -- plumbing -------------------------------------------------------------------
    def _refresh_at(self, cred: Credential) -> float:
        return (cred.expires_at or self._clock()) - self.cfg.expiry_skew_s

    def _credential(
        self,
        body: Mapping,
        mode: IdentityMode,
        server: McpServerSpec,
        subject_fallback: str | None = None,
    ) -> Credential:
        token = body["access_token"]
        c = _claims(token)
        exp = c.get("exp") or (self._clock() + float(body.get("expires_in", 60)))
        if mode is IdentityMode.AGENT:
            subject = str(c.get("sub") or self.cfg.agent_client_id)
            actor = None
        else:
            subject = str(c.get("sub") or subject_fallback or "")
            actor = None
        return Credential(
            token=token,
            mode=mode,
            subject=subject,
            actor=actor if mode is not IdentityMode.AGENT else self.cfg.agent_client_id,
            audience=_audience(server),
            expires_at=float(exp),
            jti=c.get("jti"),
        )

    async def _post(
        self, form: dict[str, str], client_id: str, secret: str, *, user_mode: bool = False
    ) -> Mapping:
        try:
            r = await self._client.post(self.cfg.token_url, data=form, auth=(client_id, secret))
        except httpx.HTTPError as e:
            raise CredentialUnavailable(
                credential_unavailable(
                    f"Token endpoint unreachable ({type(e).__name__}).", retryable=True
                )
            ) from None
        if r.status_code == 200:
            try:
                body = r.json()
                body["access_token"]
                return body
            except Exception:
                pass
            raise CredentialUnavailable(
                credential_unavailable("Token endpoint returned an unusable response.")
            )
        err = {}
        try:
            err = r.json()
        except Exception:
            pass
        code = str(err.get("error", r.status_code))
        desc = str(err.get("error_description", ""))[:200]
        detail = f"Token endpoint refused the request: {code}" + (f" ({desc})" if desc else "")
        if user_mode:
            # Any failure of an exchange of the user's token (expired, revoked, wrong audience)
            # is fixed by a fresh login, so hold the session rather than fail it. A config
            # problem would loop here too, but `detail` shows the Keycloak reason.
            raise CredentialUnavailable(
                waiting_for_user(
                    "The signed-in user's token could not be exchanged: " + detail,
                    reason=code,
                ),
                wait_for_user=True,
            )
        raise CredentialUnavailable(
            credential_unavailable(detail, reason=code, retryable=r.status_code >= 500)
        )


class StaticCredentialBroker:
    """Tests/dev without Keycloak. `tokens` maps mode -> token string (default "static-<mode>").
    Mirrors the real broker's contract: USER without extra["user_token"] waits for the user."""

    def __init__(self, tokens: Mapping[IdentityMode, str] | None = None, agent_id="hollow-agent"):
        self.tokens = dict(tokens or {})
        self.agent_id = agent_id
        self.calls: list[tuple[str, str, IdentityMode]] = []

    async def credential_for(
        self, *, server: McpServerSpec, tool: str, request: RequestContext
    ) -> Credential:
        mode = server.identity_for(tool)
        self.calls.append((server.name, tool, mode))
        if mode is IdentityMode.USER_CONNECTED:
            raise CredentialUnavailable(
                credential_unavailable(
                    "user_connected is not implemented", reason="not-implemented"
                )
            )
        if mode is IdentityMode.USER and not request.extra.get("user_token"):
            raise CredentialUnavailable(
                waiting_for_user("No signed-in user on this request."), wait_for_user=True
            )
        sub = request.principal.subject if mode is not IdentityMode.AGENT else self.agent_id
        return Credential(
            token=self.tokens.get(mode, f"static-{mode.value}"),
            mode=mode,
            subject=sub,
            actor=self.agent_id if mode is not IdentityMode.USER else None,
            audience=server.audience or server.name,
            expires_at=time.time() + 3600,
            jti=f"static-{mode.value}-{len(self.calls)}",
        )
