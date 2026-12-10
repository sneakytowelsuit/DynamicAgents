import { createContext, useContext, useMemo, type ReactNode } from 'react'
import { AuthProvider, hasAuthParams, useAuth } from 'react-oidc-context'
import { WebStorageStateStore } from 'oidc-client-ts'
import { config } from './config'
import { useEffect, useRef } from 'react'

export interface AuthApi {
  getToken: () => Promise<string | null>
  renew: () => Promise<string | null>
  logout: () => void
}
const Ctx = createContext<AuthApi | null>(null)

export function useAuthApi(): AuthApi {
  const v = useContext(Ctx)
  if (!v) throw new Error('AuthApi missing')
  return v
}

const oidcConfig = {
  authority: config.authority,
  client_id: config.clientId,
  redirect_uri: config.redirectUri,
  post_logout_redirect_uri: config.redirectUri,
  scope: 'openid profile email',
  response_type: 'code', // PKCE S256 is used by oidc-client-ts for the code flow
  automaticSilentRenew: true,
  userStore: new WebStorageStateStore({ store: window.sessionStorage }),
  onSigninCallback: () => window.history.replaceState({}, document.title, window.location.pathname),
}

function Gate({ children }: { children: ReactNode }) {
  const auth = useAuth()
  const tried = useRef(false)
  const { isLoading, isAuthenticated, activeNavigator, error, signinRedirect, signinSilent, removeUser, signoutRedirect } =
    auth
  const userRef = useRef(auth.user)
  useEffect(() => {
    userRef.current = auth.user
  }, [auth.user])

  useEffect(() => {
    if (!isLoading && !isAuthenticated && !activeNavigator && !error && !hasAuthParams() && !tried.current) {
      tried.current = true
      void signinRedirect()
    }
  }, [isLoading, isAuthenticated, activeNavigator, error, signinRedirect])

  const api = useMemo<AuthApi>(
    () => ({
      getToken: async () => {
        const u = userRef.current
        if (u && !u.expired) return u.access_token
        try {
          return (await signinSilent())?.access_token ?? null
        } catch {
          return null
        }
      },
      renew: async () => {
        try {
          return (await signinSilent())?.access_token ?? null
        } catch {
          return null
        }
      },
      logout: () => {
        // signoutRedirect reads the stored id_token (sent as id_token_hint, which Keycloak
        // requires) and removes the user itself. Removing the user first loses the hint and
        // Keycloak answers 400 "Missing parameters: id_token_hint".
        signoutRedirect().catch(async () => {
          await removeUser() // IdP unreachable: at least end the local session
          window.location.assign('/')
        })
      },
    }),
    [signinSilent, removeUser, signoutRedirect],
  )

  if (error) {
    return (
      <div className="center-screen" role="alert">
        <h1>Sign-in failed</h1>
        <p>{error.message}</p>
        <button onClick={() => void signinRedirect()}>Try again</button>
      </div>
    )
  }
  if (isLoading || !isAuthenticated) {
    return <div className="center-screen" role="status">Signing in…</div>
  }
  return <Ctx.Provider value={api}>{children}</Ctx.Provider>
}

export function OidcShell({ children }: { children: ReactNode }) {
  return (
    <AuthProvider {...oidcConfig}>
      <Gate>{children}</Gate>
    </AuthProvider>
  )
}

export function MockAuthShell({ children }: { children: ReactNode }) {
  const api = useMemo<AuthApi>(
    () => ({ getToken: async () => 'mock', renew: async () => 'mock', logout: () => window.location.reload() }),
    [],
  )
  return <Ctx.Provider value={api}>{children}</Ctx.Provider>
}
