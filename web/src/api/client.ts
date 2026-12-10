import { runStream } from './sse'
import {
  ApiError,
  type Api,
  type Approval,
  type ApprovalState,
  type Me,
  type PolicyInput,
  type SessionDetail,
  type SessionSummary,
  type StreamHandlers,
} from './types'

export interface TokenSource {
  getToken: () => Promise<string | null>
  /** Force a token renewal (silent signin). Returns the new access token, if any. */
  renew: () => Promise<string | null>
}

async function errorMessage(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: unknown }
    if (typeof body.detail === 'string') return body.detail
    if (body.detail !== undefined) return JSON.stringify(body.detail)
  } catch {
    /* not json */
  }
  return res.statusText || `HTTP ${res.status}`
}

export class HttpApi implements Api {
  private tokens: TokenSource
  private fetchImpl: typeof fetch
  private base: string

  constructor(tokens: TokenSource, opts: { base?: string; fetchImpl?: typeof fetch } = {}) {
    this.tokens = tokens
    this.base = opts.base ?? ''
    this.fetchImpl = opts.fetchImpl ?? ((...a) => fetch(...a))
  }

  private async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    const attempt = async (token: string | null) => {
      const headers: Record<string, string> = { Accept: 'application/json' }
      if (token) headers.Authorization = `Bearer ${token}`
      if (body !== undefined) headers['Content-Type'] = 'application/json'
      return this.fetchImpl(this.base + path, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
      })
    }
    let res = await attempt(await this.tokens.getToken())
    if (res.status === 401) {
      // token expired: renew then retry exactly once
      res = await attempt(await this.tokens.renew())
    }
    if (!res.ok) throw new ApiError(res.status, await errorMessage(res))
    return (await res.json()) as T
  }

  me = () => this.request<Me>('GET', '/api/me')
  listSessions = () => this.request<SessionSummary[]>('GET', '/api/sessions')
  createSession = (title?: string) =>
    this.request<SessionSummary>('POST', '/api/sessions', title ? { title } : {})
  getSession = (id: string) => this.request<SessionDetail>('GET', `/api/sessions/${encodeURIComponent(id)}`)
  sendMessage = (id: string, prompt: string, policy?: PolicyInput) =>
    this.request<{ request_id: string }>(
      'POST',
      `/api/sessions/${encodeURIComponent(id)}/messages`,
      policy ? { prompt, policy } : { prompt },
    )
  listApprovals = (state?: ApprovalState) =>
    this.request<Approval[]>('GET', `/api/approvals${state ? `?state=${state}` : ''}`)
  decide = (id: string, granted: boolean, note?: string) =>
    this.request<Approval>('POST', `/api/approvals/${encodeURIComponent(id)}/decision`, {
      granted,
      ...(note ? { note } : {}),
    })

  stream(sessionId: string, lastEventId: number | null, handlers: StreamHandlers, signal: AbortSignal) {
    return runStream({
      url: `${this.base}/api/sessions/${encodeURIComponent(sessionId)}/events`,
      getToken: this.tokens.getToken,
      renew: this.tokens.renew,
      lastEventId,
      handlers,
      signal,
      fetchImpl: this.fetchImpl,
    })
  }
}
