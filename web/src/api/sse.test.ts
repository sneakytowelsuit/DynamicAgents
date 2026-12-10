import { describe, expect, it } from 'vitest'
import { parseEnvelope, parseNotification, runNotificationStream, runStream } from './sse'
import type { HollowEventEnvelope, StreamStatus } from './types'

describe('parseEnvelope', () => {
  it('parses a full envelope', () => {
    const e = parseEnvelope(JSON.stringify({ type: 'text', session_id: 's', request_id: 'r', seq: 3, data: { text: 'x' } }))
    expect(e).toMatchObject({ type: 'text', seq: 3, data: { text: 'x' } })
  })
  it('falls back to the SSE id for seq and rejects garbage', () => {
    expect(parseEnvelope(JSON.stringify({ type: 'done' }), '7')?.seq).toBe(7)
    expect(parseEnvelope('not json')).toBeNull()
    expect(parseEnvelope(JSON.stringify({ nope: 1 }), '1')).toBeNull()
  })
})

function sseResponse(body: string): Response {
  const enc = new TextEncoder()
  const stream = new ReadableStream({
    start(c) {
      c.enqueue(enc.encode(body))
      c.close()
    },
  })
  return new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } })
}
const frame = (seq: number, type: string, data: object) =>
  `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ type, session_id: 's', request_id: 'r', seq, data })}\n\n`

describe('runStream', () => {
  it('sends bearer, resumes with Last-Event-ID after a close, and renews on 401', async () => {
    const calls: { auth: string | undefined; last: string | undefined }[] = []
    const ctl = new AbortController()
    const got: HollowEventEnvelope[] = []
    const statuses: StreamStatus[] = []
    let renews = 0
    const fetchImpl = (async (_url: unknown, init: RequestInit) => {
      const h = init.headers as Record<string, string>
      calls.push({ auth: h.Authorization, last: h['Last-Event-ID'] })
      if (calls.length === 1) return new Response('{}', { status: 401 })
      if (calls.length === 2) return sseResponse(`: keep-alive\n\n${frame(1, 'text', { text: 'a' })}${frame(2, 'text', { text: 'b' })}`)
      return sseResponse(frame(3, 'done', {}))
    }) as unknown as typeof fetch

    await runStream({
      url: '/api/sessions/s/events',
      getToken: async () => (renews ? 'new' : 'old'),
      renew: async () => (renews++, 'new'),
      lastEventId: null,
      handlers: { onEvent: (e) => (got.push(e), e.seq === 3 && ctl.abort()), onStatus: (s) => statuses.push(s) },
      signal: ctl.signal,
      fetchImpl,
      backoff: () => 1,
    })
    expect(renews).toBe(1)
    expect(calls[0]).toEqual({ auth: 'Bearer old', last: undefined })
    expect(calls[1]?.auth).toBe('Bearer new')
    expect(calls[2]?.last).toBe('2')
    expect(got.map((e) => e.seq)).toEqual([1, 2, 3])
    expect(statuses).toContain('reconnecting')
  })
})

describe('runNotificationStream', () => {
  const note = (id: string, extra: object = {}) =>
    `id: ${id}\nevent: notification\ndata: ${JSON.stringify({ id, type: 'reminder', data: {}, created_at: 1, read_at: null, resolved_at: null, session_id: null, approval_id: 'a', ...extra })}\n\n`

  it('parses notifications, ignores junk, and resumes with the last notification id', async () => {
    const lasts: (string | undefined)[] = []
    const ctl = new AbortController()
    const got: string[] = []
    const fetchImpl = (async (_url: unknown, init: RequestInit) => {
      lasts.push((init.headers as Record<string, string>)['Last-Event-ID'])
      if (lasts.length === 1) return sseResponse(`${note('n1')}data: not json\n\n${note('n2')}`)
      return sseResponse(note('n3'))
    }) as unknown as typeof fetch
    await runNotificationStream({
      url: '/api/notifications/stream',
      getToken: async () => 'tok',
      renew: async () => 'tok',
      onNotification: (n) => (got.push(n.id), n.id === 'n3' && ctl.abort()),
      signal: ctl.signal,
      fetchImpl,
      backoff: () => 1,
    })
    expect(got).toEqual(['n1', 'n2', 'n3'])
    expect(lasts).toEqual([undefined, 'n2'])
  })

  it('a resolution frame (no id line) is delivered but does not move the resume point', async () => {
    const lasts: (string | undefined)[] = []
    const ctl = new AbortController()
    const got: [string, number | null][] = []
    const resolved = `event: notification\ndata: ${JSON.stringify({ id: 'n1', type: 'reminder', data: {}, created_at: 1, read_at: null, resolved_at: 5, session_id: null, approval_id: 'a' })}\n\n`
    const fetchImpl = (async (_url: unknown, init: RequestInit) => {
      lasts.push((init.headers as Record<string, string>)['Last-Event-ID'])
      if (lasts.length === 1) return sseResponse(`${note('n1')}${note('n2')}${resolved}`)
      return sseResponse(note('n3'))
    }) as unknown as typeof fetch
    await runNotificationStream({
      url: '/api/notifications/stream',
      getToken: async () => 'tok',
      renew: async () => 'tok',
      onNotification: (n) => (got.push([n.id, n.resolved_at]), n.id === 'n3' && ctl.abort()),
      signal: ctl.signal,
      fetchImpl,
      backoff: () => 1,
    })
    expect(got).toEqual([['n1', null], ['n2', null], ['n1', 5], ['n3', null]])
    expect(lasts).toEqual([undefined, 'n2'])
  })

  it('parseNotification rejects anything without an id and a type', () => {
    expect(parseNotification('{}')).toBeNull()
    expect(parseNotification('[1]')).toBeNull()
    expect(parseNotification(JSON.stringify({ id: 'x', type: 'reminder' }))?.id).toBe('x')
  })
})
