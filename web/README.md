# hollow web

React + TypeScript (Vite) chat client for the hollow agent. Talks to the API per the "Phase 2: service contract" in `../DESIGN.md`.

## Run

```sh
direnv exec .. pnpm install
direnv exec .. pnpm dev        # http://localhost:5173, proxies /api -> http://127.0.0.1:8000
direnv exec .. pnpm build | test | lint
```

Auth is OIDC auth-code + PKCE against Keycloak (react-oidc-context), with silent renew. The user is stored in sessionStorage.

## Env vars (Vite)

| Var | Default |
|---|---|
| `VITE_OIDC_AUTHORITY` | `http://localhost:8180/realms/hollow` |
| `VITE_OIDC_CLIENT_ID` | `hollow-web` |
| `VITE_MOCK` | unset; `1` runs against an in-memory fake API, no Keycloak or backend needed |

The redirect URI is the page origin (`http://localhost:5173/`); scopes are `openid profile email`.

## Mock mode

`VITE_MOCK=1 direnv exec .. pnpm dev`. Try: a normal prompt (streamed text, tool call, skill loaded), a prompt containing "deploy" (pending gate, approval request, self-approval blocked), a prompt containing "halt" (halting gate). A seeded approval from "bob" can be approved from the inbox.

## Notes

* SSE uses `@microsoft/fetch-event-source` so `Authorization` is sent; reconnects with backoff and `Last-Event-ID`. A 401 triggers a token renew and a retry (same for REST calls).
* The reducer (`src/state/reducer.ts`) dedupes by `seq`, so history plus the live stream never double-render.
* `user_prompt` events (`{prompt, continuation}`) render the user bubble; `continuation: true` renders as a system line. The sent prompt is shown optimistically and replaced by `request_id`.
* The Approvals badge counts approvals with `can_decide: true`.
