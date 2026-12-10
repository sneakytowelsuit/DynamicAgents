import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { MockApi } from '../api/mock'
import type { Approval } from '../api/types'
import { ApprovalRow } from './ApprovalsInbox'
import { RequesterCard } from './RequesterCard'

const api = new MockApi()
const base: Approval = {
  id: 'ap1', session_id: 's', skill: 'deploy-prod', gate: 'change_window', reason: 'needs sign-off',
  requested_by: 'bob', requested_by_name: 'Bob', state: 'requested',
}
const html = (el: React.ReactElement) => renderToStaticMarkup(el)

describe('approver row', () => {
  const a: Approval = {
    ...base, can_decide: true, summary: 'Requests to deploy a build.', justification: 'Customer escalation',
    decision_deadline: Date.now() / 1000 + 86400,
    chain: [{ id: 'old', state: 'rejected', decided_by: 'dave', note: 'too early' }],
    scheduled: false, my_reminder_at: Date.now() / 1000 + 3600,
    // a stale server could still send these: they must never be rendered
    ...({ prompt_excerpt: 'SECRET-PROMPT-TEXT' } as object),
  }
  const out = html(<ApprovalRow a={a} api={api} onDone={() => {}} />)
  it('shows the summary, justification, deadline, chain and snooze, never the prompt', () => {
    expect(out).toContain('Requests to deploy a build.')
    expect(out).toContain('Customer escalation')
    expect(out).toContain('Decide by')
    expect(out).toContain('too early')
    expect(out).toContain('snoozed until')
    expect(out).not.toContain('SECRET-PROMPT-TEXT')
  })
  it('offers the scheduling, snooze and auto-approve actions', () => {
    for (const label of ['Approve at…', 'Decide later…', 'Approve + auto-approve…', 'Reject']) expect(out).toContain(label)
  })
  it('disables actions the caller cannot take and says why', () => {
    const x = html(<ApprovalRow a={{ ...a, can_decide: false, why: 'self-approval is not allowed' }} api={api} onDone={() => {}} />)
    expect(x).toContain('self-approval is not allowed')
    expect(x).toMatch(/<button[^>]*disabled[^>]*>Approve<\/button>/)
  })
})

describe('requester card', () => {
  const card = (a: Approval) => html(<ul><RequesterCard a={a} api={api} onChanged={() => {}} /></ul>)
  it('asks the requester to review and send an unshared summary', () => {
    const x = card({ ...base, shared: false, needs_review: true, summary: 'Requests use of deploy-prod.', summary_editable: true })
    expect(x).toContain('Review &amp; send to approvers')
    expect(x).toContain('Requests use of deploy-prod.')
    expect(x).toContain('Send to approvers')
  })
  it('offers Request again with cooldown and cap info after a rejection', () => {
    const can = card({ ...base, state: 'rejected', decided_by: 'dave', note: 'no', rerequest: { can: true, after: null, reason: null, cooldown_s: 300, max: 3, used: 1 } })
    expect(can).toContain('Request again')
    expect(can).toContain('1 of 3 re-requests used')
    const wait = card({ ...base, state: 'rejected', rerequest: { can: false, after: Date.now() / 1000 + 120, reason: 'please wait', cooldown_s: 300, max: 3, used: 1 } })
    expect(wait).not.toContain('>Request again<')
    expect(wait).toContain('300s cooldown')
  })
  it('shows a scheduled grant', () => {
    const x = card({ ...base, state: 'granted', decided_by: 'dave', scheduled: true, effective_at: Date.now() / 1000 + 3600 })
    expect(x).toContain('takes effect at')
    expect(x).toContain('continues automatically')
  })
})
