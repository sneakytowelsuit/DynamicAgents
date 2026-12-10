import { asProblem, type HollowEventEnvelope, type Problem } from '../api/types'

export type ChatItem =
  | { kind: 'user'; id: string; requestId: string; text: string; optimistic?: boolean }
  | { kind: 'system'; id: string; requestId: string; text: string }
  | { kind: 'assistant'; id: string; requestId: string; text: string }
  | {
      kind: 'tool'
      id: string
      requestId: string
      toolUseId: string
      name: string
      input: unknown
      result?: string
      isError?: boolean
    }
  | { kind: 'gate'; id: string; requestId: string; data: GateData }
  | { kind: 'skill_loaded'; id: string; requestId: string; skill: string }
  | {
      kind: 'approval_requested'
      id: string
      requestId: string
      approvalId: string | null
      skill: string | null
      gate: string | null
      reason: string
      problem?: Problem
    }
  | {
      kind: 'approval_decided'
      id: string
      requestId: string
      approvalId: string | null
      granted: boolean | null
      decidedBy: string | null
      note: string | null
      skill: string | null
      /** a grant that takes effect later (epoch seconds) */
      effectiveAt: number | null
      expired: boolean
    }
  | { kind: 'halted'; id: string; requestId: string; reasons: string[]; problems: Problem[] }
  | { kind: 'error'; id: string; requestId: string; message: string }
  | { kind: 'done'; id: string; requestId: string; data: DoneData }
  | { kind: 'plan'; id: string; requestId: string; data: Record<string, unknown> }

export interface GateData {
  stage: string
  skill: string | null
  verdict: string
  halt: boolean
  reasons: string[]
  outcomes: { gate: string; verdict: string; reason: string | null; on_deny?: string; problem?: Problem }[]
  /** RFC 9457 problem for the decision (absent when allowed or from older servers) */
  problem?: Problem
}

export interface DoneData {
  halted?: boolean
  interrupted?: boolean
  is_error?: boolean
  cost_usd?: number | null
  num_turns?: number | null
  duration_ms?: number | null
}

export interface ChatState {
  items: ChatItem[]
  lastSeq: number | null
  /** request currently running, if any */
  activeRequest: string | null
  ended: string[]
}

export const initialChatState: ChatState = { items: [], lastSeq: null, activeRequest: null, ended: [] }

export type ChatAction =
  | { type: 'event'; event: HollowEventEnvelope }
  | { type: 'history'; events: HollowEventEnvelope[] }
  | { type: 'sent'; requestId: string; prompt: string }
  | { type: 'reset' }

const str = (v: unknown): string | null => (typeof v === 'string' ? v : null)
const strs = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : [])

function stringify(v: unknown): string {
  if (typeof v === 'string') return v
  try {
    return JSON.stringify(v, null, 2)
  } catch {
    return String(v)
  }
}

function applyEvent(state: ChatState, ev: HollowEventEnvelope): ChatState {
  if (state.lastSeq !== null && ev.seq <= state.lastSeq) return state // dedupe (history vs resume)
  const d = ev.data
  const base = { id: `e${ev.seq}`, requestId: ev.request_id }
  let items = state.items
  let active = state.activeRequest
  let ended = state.ended

  switch (ev.type) {
    case 'user_prompt': {
      const text = str(d.prompt) ?? ''
      const idx = items.findIndex((i) => i.kind === 'user' && i.optimistic && i.requestId === ev.request_id)
      if (d.continuation === true) {
        items = [...items, { kind: 'system', ...base, text: 'Continuing after approval' }]
      } else if (idx >= 0) {
        items = items.map((i, n) => (n === idx ? { kind: 'user', ...base, text } : i))
      } else {
        items = [...items, { kind: 'user', ...base, text }]
      }
      break
    }
    case 'text': {
      const delta = str(d.text) ?? ''
      const last = items[items.length - 1]
      if (last && last.kind === 'assistant' && last.requestId === ev.request_id) {
        items = [...items.slice(0, -1), { ...last, text: last.text + delta }]
      } else {
        items = [...items, { kind: 'assistant', ...base, text: delta }]
      }
      break
    }
    case 'tool_use':
      items = [
        ...items,
        {
          kind: 'tool',
          ...base,
          toolUseId: str(d.id) ?? base.id,
          name: str(d.name) ?? 'tool',
          input: d.input,
        },
      ]
      break
    case 'tool_result': {
      const tid = str(d.tool_use_id)
      const content = stringify(d.content)
      const isError = d.is_error === true
      const found = items.some((i) => i.kind === 'tool' && i.toolUseId === tid)
      items = found
        ? items.map((i) => (i.kind === 'tool' && i.toolUseId === tid ? { ...i, result: content, isError } : i))
        : [...items, { kind: 'tool', ...base, toolUseId: tid ?? base.id, name: 'tool', input: undefined, result: content, isError }]
      break
    }
    case 'gate': {
      const outcomes = Array.isArray(d.outcomes) ? (d.outcomes as GateData['outcomes']) : []
      items = [
        ...items,
        {
          kind: 'gate',
          ...base,
          data: {
            stage: str(d.stage) ?? '',
            skill: str(d.skill),
            verdict: str(d.verdict) ?? 'allow',
            halt: d.halt === true,
            reasons: strs(d.reasons),
            outcomes,
            problem: asProblem(d.problem),
          },
        },
      ]
      break
    }
    case 'skill_loaded':
      items = [...items, { kind: 'skill_loaded', ...base, skill: str(d.skill) ?? str(d.name) ?? '?' }]
      break
    case 'approval_requested':
      items = [
        ...items,
        {
          kind: 'approval_requested',
          ...base,
          approvalId: str(d.approval_id),
          skill: str(d.skill),
          gate: str(d.gate),
          reason: str(d.reason) ?? '',
          problem: asProblem(d.problem),
        },
      ]
      break
    case 'approval_decided': {
      const state2 = str(d.state)
      items = [
        ...items,
        {
          kind: 'approval_decided',
          ...base,
          approvalId: str(d.approval_id) ?? str(d.id),
          granted: typeof d.granted === 'boolean' ? d.granted : state2 ? state2 === 'granted' : null,
          decidedBy: str(d.decided_by_name ?? d.decided_by),
          note: str(d.note),
          skill: str(d.skill),
          effectiveAt: typeof d.effective_at === 'number' ? d.effective_at : null,
          expired: state2 === 'expired',
        },
      ]
      break
    }
    case 'halted':
      items = [...items, {
          kind: 'halted',
          ...base,
          reasons: strs(d.reasons),
          problems: Array.isArray(d.problems) ? d.problems.map(asProblem).filter((p): p is Problem => !!p) : [],
        }]
      break
    case 'error':
      items = [...items, { kind: 'error', ...base, message: str(d.message) ?? 'Unknown error' }]
      break
    case 'done':
      items = [...items, { kind: 'done', ...base, data: d as DoneData }]
      break
    case 'plan':
      items = [...items, { kind: 'plan', ...base, data: d }]
      break
  }

  // Running-turn tracking. approval_decided is out-of-band and never starts a turn.
  if (ev.type === 'done' || ev.type === 'error') {
    if (ev.request_id && !ended.includes(ev.request_id)) ended = [...ended, ev.request_id]
    if (active === ev.request_id) active = null
  } else if (ev.type !== 'approval_decided' && ev.request_id && !ended.includes(ev.request_id)) {
    active = ev.request_id
  }
  return { items, lastSeq: ev.seq, activeRequest: active, ended }
}

export function chatReducer(state: ChatState, action: ChatAction): ChatState {
  switch (action.type) {
    case 'reset':
      return initialChatState
    case 'event':
      return applyEvent(state, action.event)
    case 'history':
      return action.events.reduce(applyEvent, state)
    case 'sent': {
      if (state.items.some((i) => i.kind === 'user' && i.requestId === action.requestId)) {
        return { ...state, activeRequest: state.ended.includes(action.requestId) ? null : action.requestId }
      }
      return {
        ...state,
        activeRequest: state.ended.includes(action.requestId) ? null : action.requestId,
        items: [
          ...state.items,
          { kind: 'user', id: `local-${action.requestId}`, requestId: action.requestId, text: action.prompt, optimistic: true },
        ],
      }
    }
  }
}
