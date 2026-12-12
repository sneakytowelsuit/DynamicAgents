import { Fragment } from 'react'
import { fmtIn, fmtTime, type Approval, type ChainEntry } from '../api/types'

/** Operator-declared argument fields, shown verbatim (distinct from the requester's summary). */
export function CallDetails({ a }: { a: { call_details?: Record<string, unknown> | null } }) {
  const entries = Object.entries(a.call_details ?? {})
  if (entries.length === 0) return null
  return (
    <div className="call-details">
      <strong className="small">Call details (verbatim, from the actual call)</strong>
      <dl className="meta">
        {entries.map(([k, v]) => (
          <Fragment key={k}>
            <dt><code>{k}</code></dt>
            <dd><code>{typeof v === 'string' ? v : JSON.stringify(v)}</code></dd>
          </Fragment>
        ))}
      </dl>
    </div>
  )
}

/** Earlier approvals this request follows (re-request chain). */
export function Chain({ chain }: { chain?: ChainEntry[] }) {
  if (!chain?.length) return null
  return (
    <details className="chain">
      <summary>Earlier requests ({chain.length})</summary>
      <ol>
        {chain.map((c) => (
          <li key={c.id}>
            {c.state}
            {c.decided_by ? ` by ${c.decided_by}` : ''}
            {c.note ? ` — “${c.note}”` : ''}
            {c.justification ? ` (requester said: “${c.justification}”)` : ''}
          </li>
        ))}
      </ol>
    </details>
  )
}

export function Deadline({ a }: { a: Approval }) {
  if (!a.decision_deadline) return null
  return (
    <>
      <dt>Decide by</dt>
      <dd>
        {fmtTime(a.decision_deadline)} <span className="muted small">(in {fmtIn(a.decision_deadline)})</span>
      </dd>
    </>
  )
}

export function StateBadges({ a }: { a: Approval }) {
  return (
    <span className="badges">
      {a.scheduled && a.effective_at ? <span className="badge sched">scheduled · {fmtTime(a.effective_at)}</span> : null}
      {a.my_reminder_at ? <span className="badge snoozed">snoozed until {fmtTime(a.my_reminder_at)}</span> : null}
      {a.via_standing ? <span className="badge sched">standing approval</span> : null}
      {a.supersedes ? <span className="badge">request again</span> : null}
    </span>
  )
}

/** Per-tool approvals: which tool, and what a grant covers. Renders nothing for load gates. */
export function ToolScope({ a }: { a: Approval }) {
  if (!a.tool) return null
  const once = a.scope !== 'tool'
  return (
    <p className="small tool-scope">
      Tool <code>{a.tool}</code> ·{' '}
      <strong>{once ? 'this exact call, once' : 'this tool for the session'}</strong>
      <span className="muted">
        {once
          ? ' (the same tool with different arguments needs a new approval)'
          : ' (any arguments, until the approval expires)'}
      </span>
    </p>
  )
}
