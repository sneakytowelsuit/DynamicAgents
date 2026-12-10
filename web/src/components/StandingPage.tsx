import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { fmtIn, fmtTime, type Api, type StandingApproval, type StandingScope } from '../api/types'
import { toastError, useToast } from './Toasts'
import { DURATIONS, HOUR } from './time'

export function StandingPage({ api }: { api: Api }) {
  const [scope, setScope] = useState<StandingScope>('mine')
  const [items, setItems] = useState<StandingApproval[] | null>(null)
  const [requester, setRequester] = useState('')
  const [gate, setGate] = useState('')
  const [skill, setSkill] = useState('')
  const [dur, setDur] = useState(String(DURATIONS[0]?.seconds ?? 3600))
  const [hours, setHours] = useState('48')
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const toast = useToast()

  const load = useCallback(async () => {
    try {
      setItems(await api.listStanding(scope))
    } catch (e) {
      toastError(toast, e, 'Could not load standing approvals')
      setItems([])
    }
  }, [api, scope, toast])

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load()
  }, [load])

  const create = async (e: FormEvent) => {
    e.preventDefault()
    setBusy(true)
    try {
      await api.createStanding({
        requester: requester.trim(),
        gate: gate.trim(),
        ...(skill.trim() ? { skill: skill.trim() } : {}),
        duration_s: dur === 'custom' ? Number(hours) * HOUR : Number(dur),
        ...(note.trim() ? { note: note.trim() } : {}),
      })
      toast('Standing approval created.')
      setRequester('')
      setNote('')
      void load()
    } catch (err) {
      toastError(toast, err, 'Could not create the standing approval')
    } finally {
      setBusy(false)
    }
  }

  const revoke = async (s: StandingApproval) => {
    try {
      await api.revokeStanding(s.id)
      toast('Revoked.')
      void load()
    } catch (err) {
      toastError(toast, err, 'Could not revoke')
    }
  }

  return (
    <div className="inbox">
      <h1>Standing approvals</h1>
      <p className="muted small">While one is active, a user&apos;s requests for that gate are approved automatically (each still leaves an approval record). Requests already waiting are not affected.</p>
      <div className="row tabs" role="tablist">
        {(['mine', 'covering', 'all'] as const).map((s) => (
          <button key={s} role="tab" aria-selected={scope === s} className={scope === s ? 'primary' : ''} onClick={() => setScope(s)}>
            {s === 'mine' ? 'Created by me' : s === 'covering' ? 'About me' : 'All (admins)'}
          </button>
        ))}
      </div>
      {items === null && <p className="muted">Loading…</p>}
      {items?.length === 0 && <p className="muted">None active.</p>}
      <ul className="cards">
        {items?.map((s) => (
          <li key={s.id} className="card info">
            <div className="card-title">{s.requester_name ?? s.requester} · gate <code>{s.gate}</code>{s.skill && <> · skill <code>{s.skill}</code></>}</div>
            <p className="small">Until {fmtTime(s.ends_at)} (in {fmtIn(s.ends_at)}) · created by {s.created_by_name ?? s.created_by}{s.note ? ` — ${s.note}` : ''}</p>
            <div className="row"><button className="danger" onClick={() => void revoke(s)}>Revoke</button></div>
          </li>
        ))}
      </ul>
      <h2>New standing approval</h2>
      <form className="panel" onSubmit={(e) => void create(e)}>
        <label>User (username, name, email or id)<input value={requester} onChange={(e) => setRequester(e.target.value)} required /></label>
        <label>Gate<input value={gate} onChange={(e) => setGate(e.target.value)} required /></label>
        <label>Skill (optional; blank covers every skill behind the gate)<input value={skill} onChange={(e) => setSkill(e.target.value)} /></label>
        <label>For
          <select value={dur} onChange={(e) => setDur(e.target.value)}>
            {DURATIONS.map((d) => <option key={d.seconds} value={d.seconds}>{d.label}</option>)}
            <option value="custom">Custom…</option>
          </select>
        </label>
        {dur === 'custom' && <label>Hours<input type="number" min={1} value={hours} onChange={(e) => setHours(e.target.value)} /></label>}
        <label>Note<input value={note} onChange={(e) => setNote(e.target.value)} /></label>
        <button className="primary" type="submit" disabled={busy}>Create</button>
        <p className="muted small">You must be allowed to approve that gate yourself.</p>
      </form>
    </div>
  )
}
