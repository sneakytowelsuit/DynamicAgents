import type {
  Api,
  Approval,
  ApprovalState,
  DecisionOptions,
  EventType,
  HollowEventEnvelope,
  Me,
  Notification,
  PolicyInput,
  ReminderResult,
  SessionDetail,
  SessionSummary,
  StandingApproval,
  StandingInput,
  StandingScope,
  StreamHandlers,
} from './types'
import { ApiError } from './types'

const ME: Me = { subject: 'alice-id', name: 'alice', email: 'alice@example.test', roles: ['user', 'senior', 'oncall'], level: 'senior' }
const delay = (ms: number) => new Promise((r) => setTimeout(r, ms))

interface Sess extends SessionSummary {
  events: HollowEventEnvelope[]
  running: boolean
}

/** In-memory fake backend with a scripted event stream. Try prompts containing "deploy" (approval flow) or "halt". */
export class MockApi implements Api {
  private sessions = new Map<string, Sess>()
  private approvals: Approval[] = []
  private listeners = new Map<string, Set<(e: HollowEventEnvelope) => void>>()
  private n = 0

  constructor() {
    const s = this.mkSession('Welcome (mock)', 'bob-id')
    this.sessions.delete(s.id)
    this.sessions.set('s-bob', { ...s, id: 's-bob', title: "Bob's release" })
    this.approvals.push({
      id: 'ap-seed',
      session_id: 's-bob',
      skill: 'deploy-prod',
      gate: 'change_window',
      reason: 'Production deploys need a manager or release-manager to approve',
      requested_by: 'bob',
      state: 'requested',
      session_title: "Bob's release",
      summary: 'Requests to deploy a build to production.',
      summary_source: 'model',
      shared: true,
      released: true,
      decision_deadline: Date.now() / 1000 + 6 * 86400,
      can_decide: true,
      why: null,
    })
  }

  private mkSession(title: string, owner: string): Sess {
    const id = `s${++this.n}`
    const s: Sess = { id, title, owner, created_at: new Date().toISOString(), events: [], running: false }
    this.sessions.set(id, s)
    return s
  }

  private emit(s: Sess, type: EventType, request_id: string, data: Record<string, unknown>) {
    const e: HollowEventEnvelope = { type, session_id: s.id, request_id, seq: s.events.length + 1, ts: new Date().toISOString(), data }
    s.events.push(e)
    this.listeners.get(s.id)?.forEach((l) => l(e))
  }

  me = async () => ME
  listSessions = async () => [...this.sessions.values()].filter((s) => s.owner === ME.subject).map(strip)
  createSession = async (title?: string) => strip(this.mkSession(title ?? 'New session', ME.subject))
  getSession = async (id: string): Promise<SessionDetail> => {
    const s = this.sessions.get(id)
    if (!s) throw new ApiError(404, 'session not found')
    return { ...strip(s), events: [...s.events] }
  }

  sendMessage = async (id: string, prompt: string, _policy?: PolicyInput) => {
    void _policy
    const s = this.sessions.get(id)
    if (!s) throw new ApiError(404, 'session not found')
    if (s.running) throw new ApiError(409, 'a turn is already running')
    s.running = true
    const rid = `req${Date.now()}`
    void this.script(s, rid, prompt)
    return { request_id: rid }
  }

  private async script(s: Sess, rid: string, prompt: string) {
    const e = (t: EventType, d: Record<string, unknown>) => this.emit(s, t, rid, d)
    e('user_prompt', { prompt, principal: ME.subject, continuation: false })
    await delay(300)
    e('plan', { halted: false, halt_reasons: [], visible: ['search'], hidden: {}, predictions: [], notes: [] })
    if (/halt/i.test(prompt)) {
      e('gate', { stage: 'precondition', skill: null, verdict: 'deny', halt: true, reasons: ['Not on VPN'], outcomes: [{ gate: 'on_vpn', verdict: 'deny', reason: 'Not on VPN', on_deny: 'halt' }] })
      e('halted', { reasons: ['Not on VPN'] })
      e('done', { halted: true })
    } else if (/deploy/i.test(prompt)) {
      e('gate', { stage: 'load', skill: 'deploy-prod', verdict: 'pending', halt: false, reasons: ['Needs approval from manager'], outcomes: [{ gate: 'change_window', verdict: 'pending', reason: 'Needs approval from manager', on_deny: 'ask' }] })
      const ap: Approval = {
        id: `ap${Date.now()}`, session_id: s.id, skill: 'deploy-prod', gate: 'change_window',
        reason: 'Needs approval from manager (roles: release-manager; min level: manager)',
        requested_by: ME.name ?? ME.subject, state: 'requested', session_title: s.title,
        summary: 'Requests use of the deploy-prod skill (gate change_window).', summary_source: 'template',
        shared: false, needs_review: true, summary_editable: true, decision_deadline: Date.now() / 1000 + 6 * 86400,
        can_decide: false, why: 'Self-approval is not allowed',
      }
      this.approvals.push(ap)
      e('approval_requested', { approval_id: ap.id, skill: 'deploy-prod', gate: 'change_window', reason: ap.reason })
      e('text', { text: 'I need approval before I can deploy. ' })
      e('done', { cost_usd: 0.0031, num_turns: 1, duration_ms: 900 })
    } else {
      e('gate', { stage: 'load', skill: 'search', verdict: 'allow', halt: false, reasons: [], outcomes: [{ gate: 'on_vpn', verdict: 'allow', reason: null, on_deny: 'deny' }] })
      e('skill_loaded', { skill: 'search' })
      e('tool_use', { id: 'tu1', name: 'Bash', input: { command: 'grep -r hollow .' } })
      await delay(400)
      e('tool_result', { tool_use_id: 'tu1', content: './README.md: hollow\n./src/main.py: import hollow', is_error: false })
      for (const w of `You said: "${prompt}". Here is a streamed reply from the mock agent.`.split(' ')) {
        await delay(60)
        e('text', { text: w + ' ' })
      }
      e('done', { cost_usd: 0.0123, num_turns: 2, duration_ms: 2100 })
    }
    s.running = false
  }

  listApprovals = async (state?: ApprovalState) => this.approvals.filter((a) => !state || a.state === state)

  decide = async (id: string, granted: boolean, note?: string, opts?: DecisionOptions) => {
    const a = this.approvals.find((x) => x.id === id)
    if (!a) throw new ApiError(404, 'approval not found')
    if (a.state !== 'requested') throw new ApiError(409, 'already decided')
    if (!a.can_decide) throw new ApiError(403, a.why ?? 'not allowed')
    a.state = granted ? 'granted' : 'rejected'
    a.decided_by = ME.name
    a.note = note ?? null
    if (granted && opts?.effective_at) {
      a.effective_at = opts.effective_at
      a.scheduled = opts.effective_at > Date.now() / 1000
    }
    const s = this.sessions.get(a.session_id)
    if (s) this.emit(s, 'approval_decided', '', { approval_id: a.id, skill: a.skill, granted, decided_by: ME.name, note: note ?? null })
    return a
  }

  sessionApprovals = async (sessionId: string) => this.approvals.filter((a) => a.session_id === sessionId)

  private find(id: string) {
    const a = this.approvals.find((x) => x.id === id)
    if (!a) throw new ApiError(404, 'approval not found')
    return a
  }

  rerequest = async (id: string, justification?: string) => {
    const old = this.find(id)
    if (old.state !== 'rejected' && old.state !== 'expired') throw new ApiError(409, 'only a rejected or expired approval can be requested again')
    const a: Approval = {
      ...old, id: `ap${Date.now()}`, state: 'requested', supersedes: old.id, justification: justification ?? null,
      shared: false, needs_review: true, can_decide: false, rerequest: null,
      chain: [...(old.chain ?? []), { id: old.id, state: old.state, decided_by: old.decided_by, note: old.note }],
    }
    old.rerequest = { can: false, after: null, reason: 'this approval was already requested again', cooldown_s: 300, max: 3, used: 1 }
    this.approvals.push(a)
    return a
  }

  updateSummary = async (id: string, summary: string | undefined, share: boolean) => {
    const a = this.find(id)
    if (a.state !== 'requested') throw new ApiError(409, 'already decided')
    if (summary !== undefined) { a.summary = summary; a.summary_source = 'requester' }
    a.shared = share
    a.needs_review = !share
    return a
  }

  setReminder = async (id: string, remindAt: number): Promise<ReminderResult> => {
    const a = this.find(id)
    a.my_reminder_at = remindAt
    const dl = a.decision_deadline ?? null
    const warning = dl !== null && remindAt > dl
      ? { code: 'reminder-after-deadline', message: 'Your reminder is after this request\'s decision deadline.', decision_deadline: dl, suggested_deadline: remindAt + 3600, max_deadline: dl * 2 }
      : null
    return { approval_id: id, remind_at: remindAt, decision_deadline: dl, warning }
  }

  extendDeadline = async (id: string, deadline: number) => {
    const a = this.find(id)
    a.decision_deadline = deadline
    return a
  }

  listNotifications = async (): Promise<Notification[]> => []
  markNotificationsRead = async () => ({ read: 0 })
  streamNotifications = (_on: (n: Notification) => void, signal: AbortSignal) =>
    new Promise<void>((resolve) => signal.addEventListener('abort', () => resolve(), { once: true }))

  private standing: StandingApproval[] = []
  listStanding = async (_scope?: StandingScope) => {
    void _scope
    return this.standing.filter((s) => s.active)
  }
  createStanding = async (input: StandingInput) => {
    const now = Date.now() / 1000
    const s: StandingApproval = {
      id: `st${Date.now()}`, requester: input.requester, gate: input.gate, skill: input.skill ?? null,
      created_by: ME.subject, created_by_name: ME.name, starts_at: now, ends_at: now + input.duration_s,
      note: input.note ?? null, revoked_at: null, revoked_by: null, active: true,
    }
    this.standing.push(s)
    return s
  }
  revokeStanding = async (id: string) => {
    const s = this.standing.find((x) => x.id === id)
    if (!s) throw new ApiError(404, 'not found')
    s.active = false
    s.revoked_at = Date.now() / 1000
    s.revoked_by = ME.subject
    return s
  }

  async stream(sessionId: string, lastEventId: number | null, h: StreamHandlers, signal: AbortSignal) {
    const s = this.sessions.get(sessionId)
    if (!s) return
    h.onStatus?.('open')
    for (const e of s.events) if (lastEventId === null || e.seq > lastEventId) h.onEvent(e)
    const set = this.listeners.get(sessionId) ?? new Set()
    this.listeners.set(sessionId, set)
    set.add(h.onEvent)
    await new Promise<void>((r) => signal.addEventListener('abort', () => r(), { once: true }))
    set.delete(h.onEvent)
    h.onStatus?.('closed')
  }
}

const strip = ({ id, title, owner, created_at }: Sess): SessionSummary => ({ id, title, owner, created_at })
