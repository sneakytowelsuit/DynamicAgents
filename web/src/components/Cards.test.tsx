import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { approverText, problemKind, type Problem } from '../api/types'
import { ChatRow, ProblemBlock, problemTitle } from './Cards'

const blocked: Problem = {
  type: 'urn:hollow:problem:gate-halted',
  title: 'Request halted by a gate',
  detail: "Only users with the role 'oncall' can use prod-database; alice has: user.",
  category: 'halted',
  gate: 'on_call_role',
  approvable: false,
  next_steps: ["This can't be approved. Only users with the role 'oncall' can do this."],
  required: { roles: ['oncall'], min_level: null },
}
const waiting: Problem = {
  type: 'urn:hollow:problem:approval-required',
  title: 'Approval required',
  detail: 'awaiting approval: Release work needs sign-off.',
  category: 'approval_required',
  approvable: true,
  approval_id: 'ap123',
  approvers: { roles: ['release-manager'], min_level: 'director', allow_self: false },
  next_steps: ["Waiting for approval from: a release-manager, or a director or above."],
}

describe('problem classification', () => {
  it('distinguishes blocked, waiting and system', () => {
    expect(problemKind(blocked)).toBe('blocked')
    expect(problemKind(waiting)).toBe('waiting')
    expect(problemKind({ type: 'x:gate-timeout', category: 'timeout' })).toBe('system')
  })
  it('falls back on type for events from older servers', () => {
    expect(problemKind({ type: 'urn:hollow:problem:gate-denied' })).toBe('blocked')
    expect(problemKind({ type: 'urn:hollow:problem:approval-required' })).toBe('waiting')
    expect(problemKind({ type: 'urn:hollow:problem:other-thing' })).toBe('other')
  })
  it('titles and approver text', () => {
    expect(problemTitle(blocked)).toBe("Blocked — can't be approved")
    expect(problemTitle(waiting)).toBe('Waiting for approval')
    expect(problemTitle({ type: 'urn:hollow:problem:other-thing' })).toBeNull()
    expect(approverText(waiting.approvers)).toBe('a release-manager, or a director or above')
  })
})

describe('ProblemBlock', () => {
  it('shows next steps and required role chips for blocked problems', () => {
    const html = renderToStaticMarkup(<ProblemBlock problem={blocked} />)
    expect(html).toContain("This can&#x27;t be approved.")
    expect(html).toContain('role oncall')
    expect(html).not.toContain('approval id')
  })
  it('shows approvers and approval id for waiting problems', () => {
    const html = renderToStaticMarkup(<ProblemBlock problem={waiting} />)
    expect(html).toContain('a release-manager, or a director or above')
    expect(html).toContain('ap123')
  })
  it('degrades gracefully without the new extensions', () => {
    const html = renderToStaticMarkup(<ProblemBlock problem={{ type: 'urn:hollow:problem:gate-denied', title: 'Denied by a gate', detail: 'nope' }} />)
    expect(html).toContain('nope')
  })
})

describe('ChatRow titles', () => {
  it('titles a halted card for a blocked problem', () => {
    const html = renderToStaticMarkup(<ChatRow item={{ kind: 'halted', id: '1', requestId: 'r', reasons: ['x'], problems: [blocked] }} />)
    expect(html).toContain('can&#x27;t be approved')
  })
})

describe('alternative skill suggestion', () => {
  it('shows validated suggestions', () => {
    const html = renderToStaticMarkup(<ProblemBlock problem={{ ...blocked, suggest: ['ticket-readonly'] }} />)
    expect(html).toContain('Alternative:')
    expect(html).toContain('ticket-readonly')
    expect(renderToStaticMarkup(<ProblemBlock problem={blocked} />)).not.toContain('Alternative:')
  })
})
