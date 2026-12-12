import { useCallback, useEffect, useState } from 'react'
import { ApiError, fmtTime, type Api, type Approval, type ReminderWarning } from '../api/types'
import { CallDetails, Chain, Deadline, StateBadges, ToolScope } from './ApprovalParts'
import { RequesterCard } from './RequesterCard'
import { toastError, useToast } from './Toasts'
import { DURATIONS, HOUR, fromLocalInput, toLocalInput } from './time'

type Panel = null | 'at' | 'later' | 'auto'

export function ApprovalRow({ a, api, onDone }: { a: Approval; api: Api; onDone: () => void }) {
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [panel, setPanel] = useState<Panel>(null)
  const [at, setAt] = useState(() => toLocalInput(Date.now() / 1000 + HOUR))
  const [later, setLater] = useState(() => toLocalInput(Date.now() / 1000 + 4 * HOUR))
  const [warning, setWarning] = useState<ReminderWarning | null>(null)
  const [autoSel, setAutoSel] = useState('3600')
  const [autoHours, setAutoHours] = useState('48')
  const toast = useToast()
  const can = a.can_decide === true

  const decide = async (granted: boolean, opts?: Parameters<Api['decide']>[3], ok?: string) => {
    setBusy(true)
    setErr(null)
    try {
      await api.decide(a.id, granted, note.trim() || undefined, opts)
      toast(ok ?? `Approval ${granted ? 'granted' : 'rejected'}.`)
      onDone()
    } catch (e) {
      toastError(toast, e, 'Could not decide')
      if (e instanceof ApiError && e.status === 409) onDone()
    } finally {
      setBusy(false)
    }
  }

  const snooze = async () => {
    const t = fromLocalInput(later)
    if (!Number.isFinite(t)) return setErr('Pick a date and time.')
    setBusy(true)
    setErr(null)
    try {
      const r = await api.setReminder(a.id, t)
      setWarning(r.warning)
      toast(`We will remind you ${fmtTime(t)}.`)
      if (!r.warning) setPanel(null)
      onDone()
    } catch (e) {
      toastError(toast, e, 'Could not set the reminder')
    } finally {
      setBusy(false)
    }
  }

  const extend = async (deadline: number) => {
    setBusy(true)
    try {
      await api.extendDeadline(a.id, deadline)
      toast(`Deadline extended to ${fmtTime(deadline)}.`)
      setWarning(null)
      setPanel(null)
      onDone()
    } catch (e) {
      toastError(toast, e, 'Could not extend the deadline')
    } finally {
      setBusy(false)
    }
  }

  const autoSeconds = autoSel === 'custom' ? Number(autoHours) * HOUR : Number(autoSel)

  return (
    <li className="card warn approval">
      <div className="card-title">
        <code>{a.skill ?? '(no skill)'}</code> · gate <code>{a.gate}</code> <StateBadges a={a} />
      </div>
      <ToolScope a={a} />
      <CallDetails a={a} />
      {a.summary && (
        <div className="requester-summary">
          <span className="muted small">Requester's summary ({a.summary_source === 'requester' ? 'written by the requester' : a.summary_source === 'model' ? 'written by a model' : 'standard text'}; not verified)</span>
          <p className="summary">{a.summary}</p>
        </div>
      )}
      <p className="muted small">Reason: {a.reason}</p>
      <dl className="meta">
        <dt>Requester</dt><dd>{a.requested_by_name ?? a.requested_by}</dd>
        {a.justification && <><dt>Justification</dt><dd>{a.justification}</dd></>}
        <Deadline a={a} />
        <dt>ID</dt><dd><code>{a.id}</code></dd>
      </dl>
      <Chain chain={a.chain} />
      <label className="note">Note (optional)
        <input value={note} onChange={(e) => setNote(e.target.value)} disabled={!can || busy} />
      </label>
      <div className="row">
        <button className="primary" disabled={!can || busy} onClick={() => void decide(true)}>Approve</button>
        <button className="danger" disabled={!can || busy} onClick={() => void decide(false)}>Reject</button>
        <button disabled={!can || busy} aria-expanded={panel === 'at'} onClick={() => setPanel(panel === 'at' ? null : 'at')}>Approve at…</button>
        <button disabled={!can || busy} aria-expanded={panel === 'later'} onClick={() => setPanel(panel === 'later' ? null : 'later')}>Decide later…</button>
        <button disabled={!can || busy} aria-expanded={panel === 'auto'} onClick={() => setPanel(panel === 'auto' ? null : 'auto')}>Approve + auto-approve…</button>
        {!can && <span className="muted small" role="note">{a.why || 'You cannot decide this approval.'}</span>}
      </div>
      {panel === 'at' && (
        <div className="panel">
          <label>Approve now, take effect at
            <input type="datetime-local" value={at} onChange={(e) => setAt(e.target.value)} />
          </label>
          <button className="primary" disabled={busy} onClick={() => {
            const t = fromLocalInput(at)
            if (!Number.isFinite(t) || t <= Date.now() / 1000) return setErr('Pick a time in the future.')
            void decide(true, { effective_at: t }, `Approved; takes effect ${fmtTime(t)}.`)
          }}>Approve for that time</button>
          <p className="muted small">The session continues automatically at that time; the grant&apos;s validity starts then.</p>
        </div>
      )}
      {panel === 'later' && (
        <div className="panel">
          <label>Remind me at
            <input type="datetime-local" value={later} onChange={(e) => { setLater(e.target.value); setWarning(null) }} />
          </label>
          <button disabled={busy} onClick={() => void snooze()}>Remind me</button>
          {warning && (
            <div className="warn-box" role="alert">
              <p>{warning.message}</p>
              <p className="small">Decision deadline: {fmtTime(warning.decision_deadline)}.</p>
              <button className="primary" disabled={busy} onClick={() => void extend(warning.suggested_deadline)}>
                Extend deadline to {fmtTime(warning.suggested_deadline)}
              </button>
            </div>
          )}
        </div>
      )}
      {panel === 'auto' && (
        <div className="panel">
          <p className="small">Approve this request, and automatically approve <strong>{a.requested_by_name ?? a.requested_by}</strong>&apos;s future requests for gate <code>{a.gate}</code> for:</p>
          <select aria-label="Auto-approve duration" value={autoSel} onChange={(e) => setAutoSel(e.target.value)}>
            {DURATIONS.map((d) => <option key={d.seconds} value={d.seconds}>{d.label}</option>)}
            <option value="custom">Custom…</option>
          </select>
          {autoSel === 'custom' && (
            <label className="inline">hours <input type="number" min={1} value={autoHours} onChange={(e) => setAutoHours(e.target.value)} /></label>
          )}
          <button className="primary" disabled={busy || !(autoSeconds > 0)} onClick={() => void decide(true, { auto_approve_s: autoSeconds }, 'Approved; standing approval created.')}>Approve + auto-approve</button>
        </div>
      )}
      {err && <p className="inline-error" role="alert">{err}</p>}
    </li>
  )
}

const short = (d?: string | null) => (d ? d.slice(0, 8) : 'none')

/** A held remote skill version (docs/mcp-skills.md): approve it to make it the served version,
 * reject it to refuse that exact content for good. No session is involved, so none of the
 * scheduling or auto-approve actions apply. */
export function SkillUpdateRow({ a, api, onDone }: { a: Approval; api: Api; onDone: () => void }) {
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const toast = useToast()
  const can = a.can_decide === true
  const decide = async (granted: boolean) => {
    setBusy(true)
    try {
      await api.decide(a.id, granted, note.trim() || undefined)
      toast(granted ? 'Skill version approved; it is now served.' : 'Skill version rejected.')
      onDone()
    } catch (e) {
      toastError(toast, e, 'Could not decide')
      if (e instanceof ApiError && e.status === 409) onDone()
    } finally {
      setBusy(false)
    }
  }
  return (
    <li className="card warn approval skill-update">
      <div className="card-title">
        Skill update · <code>{a.skill ?? '(unknown)'}</code> from <code>{a.source ?? a.session_id}</code>
      </div>
      <p className="summary">{a.summary}</p>
      <dl className="meta">
        <dt>Version</dt>
        <dd><code>{short(a.from_digest)}</code> → <code>{short(a.skill_digest)}</code></dd>
        <dt>Meanwhile</dt>
        <dd>{a.from_digest ? 'the current approved version keeps serving' : 'the skill is not offered until approved'}</dd>
        <dt>ID</dt><dd><code>{a.id}</code></dd>
      </dl>
      <label className="note">Note (optional)
        <input value={note} onChange={(e) => setNote(e.target.value)} disabled={!can || busy} />
      </label>
      <div className="row">
        <button className="primary" disabled={!can || busy} onClick={() => void decide(true)}>Approve</button>
        <button className="danger" disabled={!can || busy} onClick={() => void decide(false)}>Reject</button>
        {!can && <span className="muted small" role="note">{a.why || 'You cannot decide this review.'}</span>}
      </div>
    </li>
  )
}

export function ApprovalsInbox({ api, onChanged, refreshKey }: { api: Api; onChanged: () => void; refreshKey: number }) {
  const [items, setItems] = useState<Approval[] | null>(null)
  const toast = useToast()

  const load = useCallback(async () => {
    try {
      setItems(await api.listApprovals('requested'))
    } catch (e) {
      toastError(toast, e, 'Could not load approvals')
      setItems((cur) => cur ?? [])
    }
  }, [api, toast])

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load()
  }, [load, refreshKey])

  const done = () => { void load(); onChanged() }
  const mine = items?.filter((a) => a.needs_review !== undefined) ?? []
  const toDecide = items?.filter((a) => a.needs_review === undefined) ?? []

  return (
    <div className="inbox">
      <h1>Approvals</h1>
      {items === null && <p className="muted">Loading…</p>}
      {mine.length > 0 && (
        <>
          <h2>Your requests</h2>
          <ul className="cards">{mine.map((a) => <RequesterCard key={a.id} a={a} api={api} onChanged={done} />)}</ul>
        </>
      )}
      <h2>Waiting for you</h2>
      {items && toDecide.length === 0 && (
        <div className="muted">
          <p>Nothing waiting for approval.</p>
          <p className="small">Only requests that need a person&apos;s approval appear here, and only once the requester has
            sent them. Blocked requests (for example, a missing role) can never be approved, so they never show up in this inbox.</p>
        </div>
      )}
      <ul className="cards">
        {toDecide.map((a) =>
          a.kind === 'skill_update'
            ? <SkillUpdateRow key={a.id} a={a} api={api} onDone={done} />
            : <ApprovalRow key={a.id} a={a} api={api} onDone={done} />)}
      </ul>
    </div>
  )
}
