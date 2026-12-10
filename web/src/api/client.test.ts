import { describe, expect, it } from 'vitest'
import { HttpApi } from './client'
import { ApiError, ProblemError, describeError } from './types'

const tokens = { getToken: async () => 't', renew: async () => 't' }
const api = (res: () => Response) => new HttpApi(tokens, { fetchImpl: (async () => res()) as typeof fetch })

const problemRes = (body: object, status: number) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/problem+json' } })

describe('HttpApi errors', () => {
  it('throws a typed ProblemError for application/problem+json', async () => {
    const p = { type: 'urn:hollow:problem:session-busy', title: 'Session is busy', status: 409, detail: 'a turn is running', retryable: true }
    const err = await api(() => problemRes(p, 409)).sendMessage('s', 'hi').catch((e) => e)
    expect(err).toBeInstanceOf(ProblemError)
    expect(err).toBeInstanceOf(ApiError)
    expect(err.status).toBe(409)
    expect(err.message).toBe('a turn is running')
    expect(err.problem).toMatchObject({ type: p.type, title: 'Session is busy', retryable: true })
    expect(describeError(err, 'x')).toEqual({ title: 'Session is busy', detail: 'a turn is running' })
  })

  it('falls back to ApiError for legacy {detail} bodies and plain failures', async () => {
    const legacy = await api(() => new Response(JSON.stringify({ detail: 'nope' }), { status: 403 })).me().catch((e) => e)
    expect(legacy).toBeInstanceOf(ApiError)
    expect(legacy).not.toBeInstanceOf(ProblemError)
    expect(legacy.message).toBe('nope')
    const plain = await api(() => new Response('oops', { status: 502, statusText: 'Bad Gateway' })).me().catch((e) => e)
    expect(plain.message).toBe('Bad Gateway')
    expect(describeError(new Error('boom'), 'x')).toEqual({ title: 'boom' })
  })

  it('keeps the status when a problem omits it', async () => {
    const err = await api(() => problemRes({ type: 'about:blank', title: 'Not Found' }, 404)).me().catch((e) => e)
    expect(err.problem.status).toBe(404)
  })
})

describe('HttpApi approvals v2', () => {
  const calls: { url: string; method: string; body: unknown }[] = []
  const rec = new HttpApi(tokens, {
    fetchImpl: (async (url: string, init: RequestInit) => {
      calls.push({ url, method: init.method ?? 'GET', body: init.body ? JSON.parse(String(init.body)) : undefined })
      return new Response('{}', { status: 200 })
    }) as unknown as typeof fetch,
  })

  it('maps each call to its endpoint and body', async () => {
    await rec.decide('a1', true, 'ok', { effective_at: 100, auto_approve_s: 3600 })
    await rec.rerequest('a1', 'urgent')
    await rec.updateSummary('a1', 'S', true)
    await rec.updateSummary('a1', undefined, false)
    await rec.setReminder('a1', 5)
    await rec.extendDeadline('a1', 9)
    await rec.listNotifications()
    await rec.listNotifications(true)
    await rec.markNotificationsRead(['n1'])
    await rec.markNotificationsRead()
    await rec.listStanding('covering')
    await rec.createStanding({ requester: 'bob', gate: 'g', duration_s: 60 })
    await rec.revokeStanding('s 1')
    expect(calls.map((c) => `${c.method} ${c.url}`)).toEqual([
      'POST /api/approvals/a1/decision',
      'POST /api/approvals/a1/rerequest',
      'PATCH /api/approvals/a1/summary',
      'PATCH /api/approvals/a1/summary',
      'POST /api/approvals/a1/reminder',
      'POST /api/approvals/a1/extend',
      'GET /api/notifications',
      'GET /api/notifications?unread=1',
      'POST /api/notifications/read',
      'POST /api/notifications/read',
      'GET /api/standing-approvals?scope=covering',
      'POST /api/standing-approvals',
      'DELETE /api/standing-approvals/s%201',
    ])
    expect(calls[0]?.body).toEqual({ granted: true, note: 'ok', effective_at: 100, auto_approve_s: 3600 })
    expect(calls[1]?.body).toEqual({ justification: 'urgent' })
    expect(calls[2]?.body).toEqual({ summary: 'S', share: true })
    expect(calls[3]?.body).toEqual({ share: false })
    expect(calls[4]?.body).toEqual({ remind_at: 5 })
    expect(calls[8]?.body).toEqual({ ids: ['n1'] })
    expect(calls[9]?.body).toEqual({})
  })
})
