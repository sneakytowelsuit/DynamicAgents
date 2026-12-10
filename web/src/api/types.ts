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

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}
