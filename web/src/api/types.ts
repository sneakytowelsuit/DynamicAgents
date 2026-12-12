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
  /** the skill source's name */
  source?: string
  /** the MCP server a remote (SEP-2640) skill came from; null for a local skill */
  origin?: string | null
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
  | 'approval_extended'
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
  client_hints?: Record<string, unknown>
}

export type ApprovalState = 'requested' | 'granted' | 'rejected' | 'expired'

export interface ApproverPolicy {
  roles?: string[]
  min_level?: string | null
  allow_self?: boolean
}

export interface ChainEntry {
  id: string
  state: ApprovalState
  decided_by?: string | null
  note?: string | null
  justification?: string | null
  created_at?: number | null
}

/** Whether (and when) the requester may ask again after a rejection or expiry. */
export interface RerequestInfo {
  can: boolean
  after: number | null
  reason: string | null
  cooldown_s: number
  max: number
  used: number
}

export interface Approval {
  id: string
  session_id: string
  skill: string | null
  gate: string
  reason: string
  /** per-tool gating: the tool the approval is for, and what a grant covers (never the args) */
  tool?: string | null
  scope?: 'call' | 'tool' | null
  /** operator-declared argument fields of the triggering call, verbatim (nothing else) */
  call_details?: Record<string, unknown> | null
  requested_by: string
  requested_by_name?: string | null
  approvers?: ApproverPolicy
  state: ApprovalState
  decided_by?: string | null
  decided_by_name?: string | null
  note?: string | null
  // approvals v2: approvers never see the prompt; the summary is written by a model or the requester
  summary?: string | null
  summary_source?: 'model' | 'requester' | 'template' | null
  shared?: boolean
  justification?: string | null
  supersedes?: string | null
  via_standing?: string | null
  created_at?: number | null
  expires_at?: number | null
  decision_deadline?: number | null
  effective_at?: number | null
  scheduled?: boolean
  chain?: ChainEntry[]
  // enrichment on GET /api/approvals
  session_title?: string
  can_decide?: boolean
  why?: string | null
  released?: boolean
  /** approver view: this caller's pending snooze */
  my_reminder_at?: number | null
  /** requester view */
  needs_review?: boolean
  summary_editable?: boolean
  rerequest?: RerequestInfo | null
  /** set on a decision response that also created a standing approval */
  standing_id?: string
  /** "skill_update": a review of a held remote skill version; it belongs to a skill source, not a session */
  kind?: 'gate' | 'skill_update'
  skill_digest?: string | null
  /** skill_update: the skill source's name (also in session_id) */
  source?: string | null
  /** skill_update, while open: the approved version that keeps serving meanwhile */
  from_digest?: string | null
}

export interface DecisionOptions {
  /** epoch seconds: grant now, effective later */
  effective_at?: number
  valid_for_s?: number
  /** also auto-approve this requester's requests for this gate for this long */
  auto_approve_s?: number
}

export interface ReminderWarning {
  code: string
  message: string
  decision_deadline: number
  suggested_deadline: number
  max_deadline: number
}

export interface ReminderResult {
  approval_id: string
  remind_at: number
  decision_deadline: number | null
  warning: ReminderWarning | null
}

export type NotificationType = 'reminder' | 'waiting_for_user' | 'skill_update'

export interface Notification {
  id: string
  type: NotificationType
  data: Record<string, unknown>
  created_at: number
  read_at: number | null
  resolved_at: number | null
  session_id: string | null
  approval_id: string | null
  // flattened reminder fields (also present in `data`)
  skill: string | null
  gate: string | null
  summary: string | null
  remind_at: number | null
}

export interface StandingApproval {
  id: string
  requester: string
  requester_name?: string | null
  gate: string
  skill: string | null
  created_by: string
  created_by_name?: string | null
  starts_at: number
  ends_at: number
  note: string | null
  revoked_at: number | null
  revoked_by: string | null
  active: boolean
}

export interface StandingInput {
  requester: string
  gate: string
  skill?: string
  duration_s: number
  note?: string
}

export type StandingScope = 'mine' | 'covering' | 'all'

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
  decide(id: string, granted: boolean, note?: string, opts?: DecisionOptions): Promise<Approval>
  /** The caller's own session's approvals (requester view: summary review, re-request). */
  sessionApprovals(sessionId: string): Promise<Approval[]>
  rerequest(id: string, justification?: string): Promise<Approval>
  updateSummary(id: string, summary: string | undefined, share: boolean): Promise<Approval>
  setReminder(id: string, remindAt: number): Promise<ReminderResult>
  extendDeadline(id: string, deadline: number): Promise<Approval>
  listNotifications(unreadOnly?: boolean): Promise<Notification[]>
  /** Mark the caller's notifications read (all when `ids` is omitted). Never deletes. */
  markNotificationsRead(ids?: string[]): Promise<{ read: number }>
  /** Live notification feed (unread backlog first); resumes with Last-Event-ID and reconnects. */
  streamNotifications(onNotification: (n: Notification) => void, signal: AbortSignal, onStatus?: (s: StreamStatus) => void): Promise<void>
  listStanding(scope?: StandingScope): Promise<StandingApproval[]>
  createStanding(input: StandingInput): Promise<StandingApproval>
  revokeStanding(id: string): Promise<StandingApproval>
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
  /** alternative skills hollow validated for this denial (visible to the session) */
  suggest?: string[]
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

/** Seconds-since-epoch to a short local date and time. */
export function fmtTime(epoch: number | null | undefined): string {
  return epoch ? new Date(epoch * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : ''
}

/** "in 5 min" / "2 h" style span for a future instant. */
export function fmtIn(epoch: number, now = Date.now() / 1000): string {
  const s = Math.round(epoch - now)
  if (s <= 0) return 'now'
  if (s < 90) return `${s}s`
  if (s < 5400) return `${Math.round(s / 60)} min`
  if (s < 129600) return `${Math.round(s / 3600)} h`
  return `${Math.round(s / 86400)} d`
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
