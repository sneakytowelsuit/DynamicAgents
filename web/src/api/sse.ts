import { fetchEventSource } from '@microsoft/fetch-event-source'
import type { HollowEventEnvelope, StreamHandlers } from './types'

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

export interface StreamOptions {
  url: string
  getToken: () => Promise<string | null>
  renew: () => Promise<string | null>
  lastEventId: number | null
  handlers: StreamHandlers
  signal: AbortSignal
  fetchImpl?: typeof fetch
  /** backoff in ms for attempt n (0-based); overridable for tests */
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
 * Long-lived SSE read with a fresh bearer token per connection, Last-Event-ID resume and
 * exponential backoff. Resolves only when aborted (or on a fatal 403/404).
 */
export async function runStream(opts: StreamOptions): Promise<void> {
  const { handlers, signal } = opts
  const backoff = opts.backoff ?? defaultBackoff
  let lastId = opts.lastEventId
  let attempt = 0
  let renewed = false
  handlers.onStatus?.('connecting')

  while (!signal.aborted) {
    const token = await opts.getToken()
    const headers: Record<string, string> = { Accept: 'text/event-stream' }
    if (token) headers.Authorization = `Bearer ${token}`
    if (lastId !== null) headers['Last-Event-ID'] = String(lastId)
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
            handlers.onStatus?.('open')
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
          const env = parseEnvelope(msg.data, msg.id)
          if (!env) return
          if (lastId === null || env.seq > lastId) lastId = env.seq
          handlers.onEvent(env)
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
        handlers.onStatus?.('closed')
        return
      }
      handlers.onStatus?.('reconnecting')
      if (opts.maxAttempts !== undefined && attempt + 1 >= opts.maxAttempts) {
        handlers.onStatus?.('closed')
        return
      }
      await sleep(backoff(attempt++), signal)
    }
  }
  handlers.onStatus?.('closed')
}
