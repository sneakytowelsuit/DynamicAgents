import { describe, expect, it } from 'vitest'
import type { EventType, HollowEventEnvelope } from '../api/types'
import { chatReducer, initialChatState, type ChatItem, type ChatState } from './reducer'

let seq = 0
const ev = (type: EventType, data: Record<string, unknown> = {}, request_id = 'r1'): HollowEventEnvelope => ({
  type,
  session_id: 's',
  request_id,
  seq: ++seq,
  data,
})
const run = (events: HollowEventEnvelope[], s: ChatState = initialChatState) =>
  events.reduce((st, event) => chatReducer(st, { type: 'event', event }), s)

describe('chatReducer', () => {
  it('concatenates text deltas per request', () => {
    const s = run([ev('text', { text: 'Hel' }), ev('text', { text: 'lo' }), ev('text', { text: '!' }, 'r2')])
    expect(s.items.map((i) => (i.kind === 'assistant' ? i.text : '?'))).toEqual(['Hello', '!'])
  })

  it('pairs tool_result with tool_use', () => {
    const s = run([
      ev('tool_use', { id: 't1', name: 'Bash', input: { command: 'ls' } }),
      ev('tool_result', { tool_use_id: 't1', content: 'a\nb', is_error: false }),
    ])
    expect(s.items).toHaveLength(1)
    expect(s.items[0]).toMatchObject({ kind: 'tool', name: 'Bash', result: 'a\nb', isError: false })
  })

  it('tracks the running turn and ignores approval_decided', () => {
    let s = run([ev('text', { text: 'x' }, 'r9')])
    expect(s.activeRequest).toBe('r9')
    s = run([ev('approval_decided', { approval_id: 'a', granted: true }, 'other')], s)
    expect(s.activeRequest).toBe('r9')
    s = run([ev('done', { cost_usd: 0.01 }, 'r9')], s)
    expect(s.activeRequest).toBeNull()
  })

  it('drops duplicate or older seqs (history then resumed stream)', () => {
    const e = ev('text', { text: 'a' })
    const s = run([e, e])
    expect(s.items).toHaveLength(1)
  })

  it('replaces the optimistic prompt by request_id and renders continuations as system', () => {
    let s = chatReducer(initialChatState, { type: 'sent', requestId: 'rq', prompt: 'hi' })
    expect(s.activeRequest).toBe('rq')
    s = run([ev('user_prompt', { prompt: 'hi', continuation: false }, 'rq')], s)
    expect(s.items).toHaveLength(1)
    expect(s.items[0]).toMatchObject({ kind: 'user', text: 'hi' })
    expect((s.items[0] as { optimistic?: boolean }).optimistic).toBeUndefined()
    s = run([ev('user_prompt', { prompt: 'Approval for x granted', continuation: true }, 'rc')], s)
    expect(s.items[1]).toMatchObject({ kind: 'system' })
  })

  it('builds gate and approval cards', () => {
    const s = run([
      ev('gate', { stage: 'load', skill: 'deploy', verdict: 'pending', halt: false, reasons: ['needs approval'], outcomes: [] }),
      ev('approval_requested', { approval_id: 'ap1', skill: 'deploy', gate: 'change_window', reason: 'needs approval' }),
      ev('halted', { reasons: ['nope'] }),
    ])
    expect(s.items.map((i) => i.kind)).toEqual(['gate', 'approval_requested', 'halted'])
  })

  it('carries RFC 9457 problems on gate, approval_requested and halted items', () => {
    const prob = { type: 'urn:hollow:problem:approval-required', title: 'Approval required', gate: 'g', approval_id: 'ap1' }
    const s = run([
      ev('gate', { stage: 'load', skill: 'k', verdict: 'pending', halt: false, reasons: ['r'], outcomes: [{ gate: 'g', verdict: 'pending', reason: 'r', problem: prob }], problem: prob }),
      ev('approval_requested', { approval_id: 'ap1', skill: 'k', gate: 'g', reason: 'r', problem: prob }),
      ev('halted', { reasons: ['x'], problems: [prob, { nope: 1 }] }),
      ev('halted', { reasons: ['legacy'] }),
    ])
    const [gate, appr, halted, legacy] = s.items as [ChatItem, ChatItem, ChatItem, ChatItem]
    expect(gate.kind === 'gate' && gate.data.problem?.type).toBe(prob.type)
    expect(gate.kind === 'gate' && gate.data.outcomes[0]?.problem?.gate).toBe('g')
    expect(appr.kind === 'approval_requested' && appr.problem?.approval_id).toBe('ap1')
    expect(halted.kind === 'halted' && halted.problems).toHaveLength(1)
    expect(legacy.kind === 'halted' && legacy.problems).toEqual([])
  })

  it('keeps approvable / next_steps / required extensions on problems', () => {
    const prob = { type: 'urn:hollow:problem:gate-halted', approvable: false, next_steps: ["This can't be approved."], required: { roles: ['oncall'], min_level: null } }
    const s = run([ev('halted', { reasons: ['x'], problems: [prob] })])
    const h = s.items[0]
    expect(h?.kind === 'halted' && h.problems[0]?.required?.roles).toEqual(['oncall'])
    expect(h?.kind === 'halted' && h.problems[0]?.approvable).toBe(false)
  })
})
