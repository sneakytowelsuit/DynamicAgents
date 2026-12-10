// Types mirroring the Phase 2 service contract (DESIGN.md) and core/types.py.

export interface Me {
  subject: string
  name: string | null
  email: string | null
  roles: string[]
  level: string | null
}

export interface SkillInfo {
  name: string
  description: string
  requires: string[]
  on_deny: string | null
}

export interface SessionSummary {
  id: string
  title: string
  owner: string
  created_at: string
}

export type EventType =
  | 'plan'
  | 'text'
  | 'tool_use'
  | 'tool_result'
  | 'gate'
  | 'skill_loaded'
  | 'approval_requested'
  | 'approval_decided'
  | 'halted'
  | 'error'
  | 'done'
  // Not in the contract yet: proposed so history can show what the user asked.
  | 'user_prompt'

export interface HollowEventEnvelope {
  type: EventType
  session_id: string
  request_id: string
  seq: number
  ts?: string
  data: Record<string, unknown>
}

export interface SessionDetail extends SessionSummary {
  events: HollowEventEnvelope[]
}

export interface PolicyInput {
  allow_skills?: string[]
  deny_skills?: string[]
  attributes?: Record<string, unknown>
}

export type ApprovalState = 'requested' | 'granted' | 'rejected' | 'expired'

export interface ApproverPolicy {
  roles?: string[]
  min_level?: string | null
  allow_self?: boolean
}

export interface Approval {
  id: string
  session_id: string
  skill: string | null
  gate: string
  reason: string
  requested_by: string
  requested_by_name?: string | null
  approvers?: ApproverPolicy
  state: ApprovalState
  decided_by?: string | null
  decided_by_name?: string | null
  note?: string | null
  // enrichment on GET /api/approvals
  session_title?: string
  prompt_excerpt?: string
  can_decide?: boolean
  why?: string | null
}

export type StreamStatus = 'connecting' | 'open' | 'reconnecting' | 'closed'

export interface StreamHandlers {
  onEvent: (ev: HollowEventEnvelope) => void
  onStatus?: (s: StreamStatus) => void
}

/** Everything the UI needs from the backend; implemented by HttpApi and MockApi. */
export interface Api {
  me(): Promise<Me>
  listSessions(): Promise<SessionSummary[]>
  createSession(title?: string): Promise<SessionSummary>
  getSession(id: string): Promise<SessionDetail>
  sendMessage(id: string, prompt: string, policy?: PolicyInput): Promise<{ request_id: string }>
  listApprovals(state?: ApprovalState): Promise<Approval[]>
  decide(id: string, granted: boolean, note?: string): Promise<Approval>
  /** Stream events until `signal` aborts. Resumes from `lastEventId` and reconnects with backoff. */
  stream(
    sessionId: string,
    lastEventId: number | null,
    handlers: StreamHandlers,
    signal: AbortSignal,
  ): Promise<void>
}

/** RFC 9457 Problem Details: standard members plus top-level extension members. */
export interface Problem {
  type: string
  title?: string
  status?: number
  detail?: string
  instance?: string
  // gate problems (hollow extension members)
  category?: string
  gate?: string
  skill?: string
  stage?: string
  retryable?: boolean
  approval_id?: string
  approvers?: ApproverPolicy
  /** true only for approval-required; absent on events from older servers */
  approvable?: boolean
  /** short user-facing sentences: what the user can do about it */
  next_steps?: string[]
  /** what a require_role/require_level gate needed */
  required?: { roles?: string[]; min_level?: string | null }
  problems?: Problem[]
  errors?: { loc: string; msg: string; type?: string }[]
  [extension: string]: unknown
}

export const PROBLEM_MEDIA_TYPE = 'application/problem+json'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

/** An HTTP error whose body was application/problem+json. */
export class ProblemError extends ApiError {
  problem: Problem
  constructor(problem: Problem, status: number) {
    super(status, problem.detail || problem.title || `HTTP ${status}`)
    this.problem = problem
  }
}

/** Title + detail for a toast or inline error, from a ProblemError or any other error. */
export function describeError(e: unknown, fallback: string): { title: string; detail?: string } {
  if (e instanceof ProblemError) {
    const { title, detail } = e.problem
    return { title: title || fallback, detail: detail && detail !== title ? detail : undefined }
  }
  return { title: e instanceof Error ? e.message : fallback }
}

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v)

/** Narrow unknown event data to a Problem (must at least carry a string `type`). */
export function asProblem(v: unknown): Problem | undefined {
  return isObj(v) && typeof v.type === 'string' ? (v as Problem) : undefined
}

export type ProblemKind = 'blocked' | 'waiting' | 'system' | 'other'

/** How to present a gate problem. Falls back on `type`/`category` for older servers. */
export function problemKind(p: Problem): ProblemKind {
  const t = p.type ?? ''
  if (p.approvable === true || p.category === 'approval_required' || t.endsWith('approval-required')) return 'waiting'
  if (p.category === 'error' || p.category === 'timeout' || /gate-(error|timeout)$/.test(t)) return 'system'
  if (p.approvable === false) return 'blocked'
  if (['halted', 'denied', 'policy'].includes(p.category ?? '') || /(gate-halted|gate-denied|policy-denied)$/.test(t)) return 'blocked'
  return 'other'
}

/** Short, plain description of who can approve (from the `approvers` member). */
export function approverText(ap?: ApproverPolicy): string {
  if (!ap) return ''
  const art = (w: string) => (/^[aeiou]/i.test(w) ? 'an' : 'a')
  const parts = [...(ap.roles ?? []).map((r) => `${art(r)} ${r}`), ap.min_level ? `${art(ap.min_level)} ${ap.min_level} or above` : '']
  return parts.filter(Boolean).join(', or ')
}
