const env = import.meta.env

export const config = {
  authority: (env.VITE_OIDC_AUTHORITY as string | undefined) ?? 'http://localhost:8180/realms/hollow',
  clientId: (env.VITE_OIDC_CLIENT_ID as string | undefined) ?? 'hollow-web',
  redirectUri: `${window.location.origin}/`,
  mock: env.VITE_MOCK === '1' || env.VITE_MOCK === 'true',
  approvalsPollMs: 10_000,
}
