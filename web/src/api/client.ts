import { runNotificationStream, runStream } from './sse'
import {
  ApiError,
  ProblemError,
  PROBLEM_MEDIA_TYPE,
  asProblem,
  type Api,
  type Approval,
  type ApprovalState,
  type DecisionOptions,
  type Notification,
  type ReminderResult,
  type StandingApproval,
  type StandingInput,
  type StandingScope,
  type Me,
  type PolicyInput,
  type SessionDetail,
  type SessionSummary,
  type StreamHandlers,
  type StreamStatus,
} from './types'

export interface TokenSource {
  getToken: () => Promise<string | null>
  /** Force a token renewal (silent signin). Returns the new access token, if any. */
  renew: () => Promise<string | null>
}

/** Parse an error response: a typed ProblemError for application/problem+json, otherwise an
 * ApiError with the best message we can find (legacy `{detail}` bodies, status text). */
async function toError(res: Response): Promise<ApiError> {
  const isProblem = (res.headers.get('content-type') ?? '').includes(PROBLEM_MEDIA_TYPE)
  try {
    const body: unknown = await res.json()
    const problem = asProblem(body)
    if (isProblem && problem) return new ProblemError({ ...problem, status: problem.status ?? res.status }, res.status)
    const detail = (body as { detail?: unknown } | null)?.detail
    if (typeof detail === 'string') return new ApiError(res.status, detail)
    if (detail !== undefined) return new ApiError(res.status, JSON.stringify(detail))
  } catch {
    /* not json */
  }
  return new ApiError(res.status, res.statusText || `HTTP ${res.status}`)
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
      const headers: Record<string, string> = { Accept: `application/json, ${PROBLEM_MEDIA_TYPE}` }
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
    if (!res.ok) throw await toError(res)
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
  decide = (id: string, granted: boolean, note?: string, opts?: DecisionOptions) =>
    this.request<Approval>('POST', `/api/approvals/${encodeURIComponent(id)}/decision`, {
      granted,
      ...(note ? { note } : {}),
      ...(opts ?? {}),
    })
  sessionApprovals = (sessionId: string) =>
    this.request<Approval[]>('GET', `/api/sessions/${encodeURIComponent(sessionId)}/approvals`)
  rerequest = (id: string, justification?: string) =>
    this.request<Approval>('POST', `/api/approvals/${encodeURIComponent(id)}/rerequest`, {
      ...(justification ? { justification } : {}),
    })
  updateSummary = (id: string, summary: string | undefined, share: boolean) =>
    this.request<Approval>('PATCH', `/api/approvals/${encodeURIComponent(id)}/summary`, {
      ...(summary !== undefined ? { summary } : {}),
      share,
    })
  setReminder = (id: string, remindAt: number) =>
    this.request<ReminderResult>('POST', `/api/approvals/${encodeURIComponent(id)}/reminder`, { remind_at: remindAt })
  extendDeadline = (id: string, deadline: number) =>
    this.request<Approval>('POST', `/api/approvals/${encodeURIComponent(id)}/extend`, { deadline })
  listNotifications = (unreadOnly = false) =>
    this.request<Notification[]>('GET', `/api/notifications${unreadOnly ? '?unread=1' : ''}`)
  markNotificationsRead = (ids?: string[]) =>
    this.request<{ read: number }>('POST', '/api/notifications/read', ids ? { ids } : {})
  streamNotifications(onNotification: (n: Notification) => void, signal: AbortSignal, onStatus?: (s: StreamStatus) => void) {
    return runNotificationStream({
      url: `${this.base}/api/notifications/stream`,
      getToken: this.tokens.getToken,
      renew: this.tokens.renew,
      onNotification,
      onStatus,
      signal,
      fetchImpl: this.fetchImpl,
    })
  }
  listStanding = (scope: StandingScope = 'mine') =>
    this.request<StandingApproval[]>('GET', `/api/standing-approvals?scope=${scope}`)
  createStanding = (input: StandingInput) => this.request<StandingApproval>('POST', '/api/standing-approvals', input)
  revokeStanding = (id: string) =>
    this.request<StandingApproval>('DELETE', `/api/standing-approvals/${encodeURIComponent(id)}`)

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
