import { useState } from 'react'
import { fmtTime, type Api, type Notification } from '../api/types'
import { unreadOf, targetOf, type Target } from '../state/notifications'
import { toastError, useToast } from './Toasts'

export function describe(n: Notification) {
  if (n.type === 'waiting_for_user') {
    const calls = Array.isArray(n.data.calls) ? (n.data.calls as string[]).join(', ') : ''
    const title = typeof n.data.title === 'string' && n.data.title ? n.data.title : n.session_id
    return (
      <>
        <strong>Session needs you:</strong> {title}
        <div className="muted small">{calls ? `Waiting to run ${calls} as you` : 'Waiting for you'}</div>
      </>
    )
  }
  if (n.type === 'skill_update') {
    const str = (v: unknown) => (typeof v === 'string' && v ? v : null)
    const source = str(n.data.source)
    const skill = str(n.data.skill) ?? n.skill ?? 'skill'
    const summary = str(n.data.summary)
    const from = str(n.data.from_digest)
    const to = str(n.data.to_digest)
    return (
      <>
        <strong>Skill update held for review:</strong>{' '}
        <code>
          {source ? `${source}/` : ''}
          {skill}
        </code>
        {summary && <div className="muted small">{summary}</div>}
        {to && (
          <div className="muted small">
            {from ?? 'new'} → {to}
          </div>
        )}
      </>
    )
  }
  return (
    <>
      <strong>Time to decide:</strong> <code>{n.skill ?? n.gate}</code>
      {n.summary && <> — {n.summary}</>}
      {n.remind_at !== null && <div className="muted small">You asked to be reminded {fmtTime(n.remind_at)}</div>}
    </>
  )
}

/** Header bell: durable notifications for the signed-in user (pushed over SSE). */
export function Notifications({
  api,
  items,
  onOpen,
  onRead,
}: {
  api: Api
  items: Notification[]
  onOpen: (t: Target) => void
  /** called after the server accepted a mark-read (`undefined` = everything) */
  onRead: (ids: string[] | undefined) => void
}) {
  const [open, setOpen] = useState(false)
  const toast = useToast()
  const unread = unreadOf(items)
  const read = async (ids?: string[]) => {
    try {
      await api.markNotificationsRead(ids)
      onRead(ids)
    } catch (e) {
      toastError(toast, e, 'Could not mark notifications read')
    }
  }
  const go = (n: Notification) => {
    if (n.read_at === null) void read([n.id])
    setOpen(false)
    onOpen(targetOf(n))
  }
  return (
    <div className="notifs">
      <button aria-label={`Notifications (${unread.length} unread)`} aria-expanded={open} onClick={() => setOpen(!open)}>
        Notifications{unread.length > 0 && <span className="badge count">{unread.length}</span>}
      </button>
      {open && (
        <div className="notif-panel" role="dialog" aria-label="Notifications">
          {items.length === 0 && <p className="muted small">Nothing needs your attention.</p>}
          <ul>
            {items.map((n) => (
              <li key={n.id} className={n.read_at === null ? 'unread' : 'muted'}>
                <button className="notif-item" onClick={() => go(n)}>
                  {describe(n)}
                </button>
              </li>
            ))}
          </ul>
          <div className="row">
            <button className="primary" onClick={() => { setOpen(false); onOpen({ kind: 'approvals' }) }}>Open Approvals</button>
            {unread.length > 0 && <button onClick={() => void read()}>Mark all read</button>}
          </div>
        </div>
      )}
    </div>
  )
}
