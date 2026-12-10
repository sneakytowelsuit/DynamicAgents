import { useCallback, useEffect, useState } from 'react'
import { ApiError, type Api, type Approval } from '../api/types'
import { useToast } from './Toasts'

function Row({ a, api, onDone }: { a: Approval; api: Api; onDone: () => void }) {
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const toast = useToast()
  const can = a.can_decide === true

  const decide = async (granted: boolean) => {
    setBusy(true)
    setErr(null)
    try {
      await api.decide(a.id, granted, note.trim() || undefined)
      toast(`Approval ${granted ? 'granted' : 'rejected'}.`)
      onDone()
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      setErr(e instanceof ApiError && e.status === 409 ? `Already decided. ${msg}` : msg)
      if (e instanceof ApiError && e.status === 409) onDone()
    } finally {
      setBusy(false)
    }
  }

  return (
    <li className="card warn approval">
      <div className="card-title">
        <code>{a.skill ?? '(no skill)'}</code> · gate <code>{a.gate}</code>
      </div>
      <p>{a.reason}</p>
      <dl className="meta">
        <dt>Requester</dt><dd>{a.requested_by_name ?? a.requested_by}</dd>
        {a.session_title && <><dt>Session</dt><dd>{a.session_title}</dd></>}
        {a.prompt_excerpt && <><dt>Prompt</dt><dd className="excerpt">{a.prompt_excerpt}</dd></>}
        <dt>ID</dt><dd><code>{a.id}</code></dd>
      </dl>
      <label className="note">Note (optional)
        <input value={note} onChange={(e) => setNote(e.target.value)} disabled={!can || busy} />
      </label>
      <div className="row">
        <button className="primary" disabled={!can || busy} onClick={() => void decide(true)}>Approve</button>
        <button className="danger" disabled={!can || busy} onClick={() => void decide(false)}>Reject</button>
        {!can && <span className="muted small" role="note">{a.why || 'You cannot decide this approval.'}</span>}
      </div>
      {err && <p className="inline-error" role="alert">{err}</p>}
    </li>
  )
}

export function ApprovalsInbox({ api, onChanged, refreshKey }: { api: Api; onChanged: () => void; refreshKey: number }) {
  const [items, setItems] = useState<Approval[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      setItems(await api.listApprovals('requested'))
      setError(null)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    }
  }, [api])

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load()
  }, [load, refreshKey])

  return (
    <div className="inbox">
      <h1>Approvals</h1>
      {error && <p className="inline-error" role="alert">{error}</p>}
      {items === null && !error && <p className="muted">Loading…</p>}
      {items?.length === 0 && (
        <div className="muted">
          <p>Nothing waiting for approval.</p>
          <p className="small">Only requests that need a person&apos;s approval appear here. Blocked requests
            (for example, a missing role) can never be approved, so they never show up in this inbox.</p>
        </div>
      )}
      <ul className="cards">
        {items?.map((a) => (
          <Row key={a.id} a={a} api={api} onDone={() => { void load(); onChanged() }} />
        ))}
      </ul>
    </div>
  )
}
