import type { SessionSummary } from '../api/types'

export type View = { kind: 'session'; id: string } | { kind: 'approvals' } | { kind: 'standing' } | { kind: 'none' }

export function Sidebar(props: {
  sessions: SessionSummary[] | null
  view: View
  approvalCount: number
  onSelect: (v: View) => void
  onCreate: () => void
  creating: boolean
}) {
  const { sessions, view } = props
  return (
    <nav className="sidebar" aria-label="Sessions">
      <button className="primary" onClick={props.onCreate} disabled={props.creating}>+ New session</button>
      <button
        className={`navitem ${view.kind === 'approvals' ? 'active' : ''}`}
        onClick={() => props.onSelect({ kind: 'approvals' })}
        aria-current={view.kind === 'approvals' ? 'page' : undefined}
      >
        Approvals
        {props.approvalCount > 0 && <span className="badge count" aria-label={`${props.approvalCount} actionable`}>{props.approvalCount}</span>}
      </button>
      <button
        className={`navitem ${view.kind === 'standing' ? 'active' : ''}`}
        onClick={() => props.onSelect({ kind: 'standing' })}
        aria-current={view.kind === 'standing' ? 'page' : undefined}
      >
        Standing approvals
      </button>
      <h2>My sessions</h2>
      {sessions === null && <p className="muted">Loading…</p>}
      {sessions?.length === 0 && <p className="muted">No sessions yet.</p>}
      <ul>
        {sessions?.map((s) => {
          const active = view.kind === 'session' && view.id === s.id
          return (
            <li key={s.id}>
              <button className={`navitem ${active ? 'active' : ''}`} aria-current={active ? 'page' : undefined} onClick={() => props.onSelect({ kind: 'session', id: s.id })}>
                <span className="ellipsis">{s.title || s.id}</span>
                <time className="muted small" dateTime={s.created_at}>{new Date(s.created_at).toLocaleDateString()}</time>
              </button>
            </li>
          )
        })}
      </ul>
    </nav>
  )
}
