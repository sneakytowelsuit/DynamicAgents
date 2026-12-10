import { fetchEventSource } from '@microsoft/fetch-event-source'
import type { HollowEventEnvelope, Notification, StreamHandlers, StreamStatus } from './types'

/** Parse one SSE `data:` payload. Returns null for anything that is not a valid envelope. */
export function parseEnvelope(data: string, sseId?: string): HollowEventEnvelope | null {
  try {
    const obj = JSON.parse(data) as Partial<HollowEventEnvelope> | null
    if (!obj || typeof obj !== 'object' || typeof obj.type !== 'string') return null
    const seq = typeof obj.seq === 'number' ? obj.seq : sseId !== undefined ? Number(sseId) : NaN
    if (!Number.isFinite(seq)) return null
    return {
      type: obj.type,
      session_id: obj.session_id ?? '',
      request_id: obj.request_id ?? '',
      seq,
      ts: obj.ts,
      data: (obj.data as Record<string, unknown> | undefined) ?? {},
    }
  } catch {
    return null
  }
}

export interface SseOptions {
  url: string
  getToken: () => Promise<string | null>
  renew: () => Promise<string | null>
  /** sent as Last-Event-ID on (re)connect */
  lastEventId: string | null
  /** Called per message. Returns the id to resume from afterwards, or null to keep the old one. */
  onMessage: (data: string, sseId: string | undefined, lastId: string | null) => string | null
  onStatus?: (s: StreamStatus) => void
  signal: AbortSignal
  fetchImpl?: typeof fetch
  /** backoff in ms for attempt n (0-based); overridable for tests */
  backoff?: (attempt: number) => number
  maxAttempts?: number
}

export interface StreamOptions {
  url: string
  getToken: () => Promise<string | null>
  renew: () => Promise<string | null>
  lastEventId: number | null
  handlers: StreamHandlers
  signal: AbortSignal
  fetchImpl?: typeof fetch
  backoff?: (attempt: number) => number
  maxAttempts?: number
}

class FatalStreamError extends Error {}

export const defaultBackoff = (n: number) => Math.min(30_000, 500 * 2 ** n) + Math.random() * 250

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) return resolve()
    const t = setTimeout(resolve, ms)
    signal.addEventListener('abort', () => (clearTimeout(t), resolve()), { once: true })
  })
}

/**
 * Long-lived authenticated SSE read: a fresh bearer token per connection, Last-Event-ID resume
 * and exponential backoff. Resolves only when aborted (or on a fatal 401/403/404).
 */
export async function runSse(opts: SseOptions): Promise<void> {
  const { signal } = opts
  const backoff = opts.backoff ?? defaultBackoff
  let lastId = opts.lastEventId
  let attempt = 0
  let renewed = false
  opts.onStatus?.('connecting')

  while (!signal.aborted) {
    const token = await opts.getToken()
    const headers: Record<string, string> = { Accept: 'text/event-stream' }
    if (token) headers.Authorization = `Bearer ${token}`
    if (lastId !== null) headers['Last-Event-ID'] = lastId
    try {
      await fetchEventSource(opts.url, {
        headers,
        signal,
        fetch: opts.fetchImpl,
        openWhenHidden: true,
        async onopen(res) {
          if (res.ok && (res.headers.get('content-type') ?? '').includes('text/event-stream')) {
            attempt = 0
            renewed = false
            opts.onStatus?.('open')
            return
          }
          if (res.status === 401 && !renewed) {
            renewed = true
            await opts.renew()
            throw new Error('unauthorized; retrying with renewed token')
          }
          if (res.status === 401 || res.status === 403 || res.status === 404) {
            throw new FatalStreamError(`stream rejected: ${res.status}`)
          }
          throw new Error(`stream failed: ${res.status}`)
        },
        onmessage(msg) {
          if (!msg.data) return
          const next = opts.onMessage(msg.data, msg.id, lastId)
          if (next !== null) lastId = next
        },
        onclose() {
          throw new Error('stream closed by server')
        },
        onerror(err) {
          throw err // handled by the outer loop (backoff + resume)
        },
      })
    } catch (e) {
      if (signal.aborted) break
      if (e instanceof FatalStreamError) {
        opts.onStatus?.('closed')
        return
      }
      opts.onStatus?.('reconnecting')
      if (opts.maxAttempts !== undefined && attempt + 1 >= opts.maxAttempts) {
        opts.onStatus?.('closed')
        return
      }
      await sleep(backoff(attempt++), signal)
    }
  }
  opts.onStatus?.('closed')
}

/** A session's event stream (numeric `seq` ids, never going backwards). */
export function runStream(opts: StreamOptions): Promise<void> {
  const { handlers } = opts
  return runSse({
    ...opts,
    lastEventId: opts.lastEventId === null ? null : String(opts.lastEventId),
    onStatus: handlers.onStatus,
    onMessage(data, sseId, lastId) {
      const env = parseEnvelope(data, sseId)
      if (!env) return null
      handlers.onEvent(env)
      return lastId === null || env.seq > Number(lastId) ? String(env.seq) : null
    },
  })
}

/** Parse one notification SSE payload; null for anything that is not a notification. */
export function parseNotification(data: string): Notification | null {
  try {
    const obj = JSON.parse(data) as Partial<Notification> | null
    if (!obj || typeof obj !== 'object' || typeof obj.id !== 'string' || typeof obj.type !== 'string') return null
    return obj as Notification
  } catch {
    return null
  }
}

/** The caller's notification stream (ids are notification ids; the server replays the unread backlog). */
export function runNotificationStream(
  opts: Omit<SseOptions, 'onMessage' | 'lastEventId'> & {
    lastEventId?: string | null
    onNotification: (n: Notification) => void
  },
): Promise<void> {
  return runSse({
    ...opts,
    lastEventId: opts.lastEventId ?? null,
    onMessage(data, sseId) {
      const n = parseNotification(data)
      if (!n) return null
      opts.onNotification(n)
      // A resolution frame has no `id:`; it must not move the resume point.
      if (n.resolved_at !== null) return null
      return sseId || n.id
    },
  })
}
