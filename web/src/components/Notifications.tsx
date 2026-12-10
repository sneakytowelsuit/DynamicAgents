import { useState } from 'react'
import { fmtTime, type Api, type Notification } from '../api/types'
import { toastError, useToast } from './Toasts'

/** Header bell: due "decide later" reminders for the signed-in approver. */
export function Notifications({ api, items, onOpen, onChanged }: { api: Api; items: Notification[]; onOpen: () => void; onChanged: () => void }) {
  const [open, setOpen] = useState(false)
  const toast = useToast()
  const clear = async () => {
    try {
      await api.clearNotifications()
      setOpen(false)
      onChanged()
    } catch (e) {
      toastError(toast, e, 'Could not clear notifications')
    }
  }
  return (
    <div className="notifs">
      <button aria-label={`Notifications (${items.length})`} aria-expanded={open} onClick={() => setOpen(!open)}>
        Reminders{items.length > 0 && <span className="badge count">{items.length}</span>}
      </button>
      {open && (
        <div className="notif-panel" role="dialog" aria-label="Reminders">
          {items.length === 0 && <p className="muted small">No reminders due.</p>}
          <ul>
            {items.map((n) => (
              <li key={n.id}>
                <strong>Time to decide:</strong> <code>{n.skill ?? n.gate}</code>
                {n.summary && <> — {n.summary}</>}
                <div className="muted small">You asked to be reminded {fmtTime(n.remind_at)}</div>
              </li>
            ))}
          </ul>
          <div className="row">
            <button className="primary" onClick={() => { setOpen(false); onOpen() }}>Open Approvals</button>
            {items.length > 0 && <button onClick={() => void clear()}>Dismiss all</button>}
          </div>
        </div>
      )}
    </div>
  )
}
