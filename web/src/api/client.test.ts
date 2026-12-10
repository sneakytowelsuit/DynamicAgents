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
