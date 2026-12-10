# Identity: who does the downstream server see?

When the agent calls a tool on a downstream MCP server (e.g. `tickets`), the **gateway** asks a
**credential broker** (`hollow.identity.KeycloakCredentialBroker`) for a token. Which token
depends on the server's `identity` mode (set by the operator in `hollow.yaml`, optionally per tool).

| Mode | Downstream sees | How |
|---|---|---|
| `user` | the **user**: `sub`=user, `aud`=`tickets-mcp`, the user's realm roles | RFC 8693 *token exchange*: hollow-runtime swaps the user's access token for one aimed at the server |
| `agent_for_user` | the **agent** token (`azp`=`hollow-agent`) plus an **actor attestation** header `X-Hollow-Actor` saying `sub`=user, `act.sub`=`hollow-agent`, `approvals`=[...] | client-credentials token + a JWT hollow signs itself |
| `agent` | the **agent** (`hollow-agent` service account) | client_credentials grant |
| `user_connected` | the user's third-party account | not implemented (raises `credential-unavailable`) |

## Concepts in one minute
* **Token exchange**: you hand Keycloak token A (the user's, made for the web app) and ask for
  token B for a different audience. Keycloak 26 only allows it if the requester client
  (`hollow-runtime`) is *in the audience of token A* (we add an audience mapper to `hollow-web`
  and `hollow-dev-cli`) and has "standard token exchange" enabled.
* **`aud`** says which server a token is for; a server must reject tokens for others.
  **`sub`** is who it is about; **`azp`** is which client asked for it; **`act`** (RFC 8693) is the
  actor who is acting on the subject's behalf.
* **Client credentials**: a client logs in as itself with its secret (no user). `hollow-agent`
  has a *service account*, which is its identity.

## Delegation finding (`act` claim)
Keycloak 26.8.2 *does* have native RFC 8693 delegation, but it is a **preview** feature
(`--features=token-exchange-delegation,parameterized-scopes`) and needs: (1) fine-grained admin
permissions v2 with a `delegate` permission for the actor client; (2) the user's login client to
have *Consent required* and to request scope `delegation:client:hollow-agent` at login, so the
user clicks a consent screen on every login session and only then gets a `may_act` claim in
their token; (3) the exchange then needs both the user token and the agent's own token.
That cannot work with the password-grant dev CLI, changes the web login flow, and needs the
user present at login, so **hollow uses the documented fallback**: the attestation. It was
not enabled or live-tested natively (decision from the docs), so the feature flag is not set.

Attestation: ES256 JWT, 120 s, claims `iss, sub, act{sub}, aud, approvals[], session_id, iat,
exp, jti`. Key: env `HOLLOW_ACTOR_KEY` (PEM) or generated into `.state/identity/actor-key.pem`.
Public key at `/.well-known/hollow-jwks.json` (mount `hollow.identity.jwks_app(signer)`).
The downstream validates the Keycloak token (it is the agent) *and* the attestation signature,
and trusts `sub`/`act`/`approvals` only from the attestation (see `verify_attestation`).
The credential's `jti` is the attestation's, because that is the audit link to who-for + approvals.

## Resume by an approver (`wait_for_user`)
A session can be resumed by an approver, who has no `user_token` for the session owner. In `user`
mode the broker then raises `CredentialUnavailable(wait_for_user=True)` with a
`waiting-for-user` problem (also on a failed/expired exchange), so the session holds until the
owner returns with a fresh token. `agent_for_user` and `agent` keep working: the approval is
the authority, and it is recorded in the attestation and audit log. The runtime passes
`request.extra["user_token"]` (fresh access token) and `request.extra["approval_ids"]`.

## Config
```yaml
identity:                      # parsed by hollow.identity.load_identity_config
  issuer: http://localhost:8180/realms/hollow
  runtime_client_id: hollow-runtime
  runtime_secret_env: HOLLOW_RUNTIME_CLIENT_SECRET   # env var NAME; dev default hollow-runtime-dev-secret
  agent_client_id: hollow-agent
  agent_secret_env: HOLLOW_AGENT_CLIENT_SECRET       # dev default hollow-agent-dev-secret
  attestation: {ttl_s: 120}
```
The realm file reads the same env vars (`${HOLLOW_RUNTIME_CLIENT_SECRET:default}`), so set them
before starting Keycloak to change the secrets. Credentials are cached per
(session, server, mode, subject[, approvals]) until 30 s before expiry; tokens are never logged.

## Inspecting tokens in dev
```sh
K=http://localhost:8180/realms/hollow/protocol/openid-connect/token
UT=$(curl -s $K -d grant_type=password -d client_id=hollow-dev-cli -d username=bob -d password=password | jq -r .access_token)
# exchange it (what the broker does for `user` mode)
curl -s $K -u hollow-runtime:hollow-runtime-dev-secret \
  -d grant_type=urn:ietf:params:oauth:grant-type:token-exchange -d subject_token=$UT \
  -d subject_token_type=urn:ietf:params:oauth:token-type:access_token -d audience=tickets-mcp | jq -r .access_token \
  | cut -d. -f2 | tr '_-' '/+' | base64 -d 2>/dev/null | jq .
```
Or paste a token into jwt.io (dev tokens only). Live test: set `HOLLOW_KC_TEST_URL` and run
`pytest tests/identity/test_live_keycloak.py -s`.
