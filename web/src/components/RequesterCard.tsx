import { useState } from 'react'
import { fmtIn, fmtTime, type Api, type Approval } from '../api/types'
import { CallDetails, Chain, StateBadges, ToolScope } from './ApprovalParts'
import { toastError, useToast } from './Toasts'

/** What the requester can do with their own approval: review and send the summary to approvers,
 * edit or withdraw it, ask again after a rejection or expiry, and see a scheduled grant. */
export function RequesterCard({ a, api, onChanged }: { a: Approval; api: Api; onChanged: () => void }) {
  const toast = useToast()
  const [text, setText] = useState(a.summary ?? '')
  const [just, setJust] = useState('')
  const [busy, setBusy] = useState(false)

  const run = async (fn: () => Promise<unknown>, ok: string, fail: string) => {
    setBusy(true)
    try {
      await fn()
      toast(ok)
      onChanged()
    } catch (e) {
      toastError(toast, e, fail)
      onChanged()
    } finally {
      setBusy(false)
    }
  }
  const head = (
    <>
      <div className="card-title">
        <code>{a.skill ?? '(no skill)'}</code> · gate <code>{a.gate}</code> <StateBadges a={a} />
      </div>
      <ToolScope a={a} />
    </>
  )

  if (a.state === 'requested') {
    const shared = a.shared === true
    const edited = text.trim() !== (a.summary ?? '').trim()
    return (
      <li className={`card ${shared ? 'warn' : 'info'} approval requester`}>
        {head}
        {shared ? (
          <p>Waiting for approval. Approvers see the summary below, never your message.</p>
        ) : (
          <p><strong>Review &amp; send to approvers.</strong> This is exactly what approvers will see in place of your message. Edit it if needed, then send.</p>
        )}
        <CallDetails a={a} />
        <label className="note">Your summary (approvers see it labelled as the requester's)
          <textarea rows={3} value={text} onChange={(e) => setText(e.target.value)} disabled={busy || a.summary_editable === false} />
        </label>
        <p className="muted small">
          {a.summary_source === 'model' && 'Written by a model from your message; it should not contain details. '}
          {a.summary_source === 'template' && 'A standard sentence (no model was used). '}
          {a.summary_source === 'requester' && 'Written by you. '}
          Reason: {a.reason}
        </p>
        {a.justification && <p className="small">Your justification: “{a.justification}”</p>}
        <Chain chain={a.chain} />
        <div className="row">
          {!shared && (
            <button className="primary" disabled={busy || !text.trim()} onClick={() => void run(() => api.updateSummary(a.id, edited ? text.trim() : undefined, true), 'Sent to approvers.', 'Could not send')}>
              Send to approvers
            </button>
          )}
          {shared && edited && (
            <button disabled={busy || !text.trim()} onClick={() => void run(() => api.updateSummary(a.id, text.trim(), true), 'Summary updated.', 'Could not update')}>Update summary</button>
          )}
          {shared && (
            <button disabled={busy} onClick={() => void run(() => api.updateSummary(a.id, undefined, false), 'Withdrawn from approvers.', 'Could not withdraw')}>Withdraw to edit</button>
          )}
        </div>
      </li>
    )
  }

  if (a.state === 'granted' && a.scheduled && a.effective_at) {
    return (
      <li className="card ok approval requester">
        {head}
        <p>Approved by <strong>{a.decided_by_name ?? a.decided_by}</strong>. It takes effect at {fmtTime(a.effective_at)} (in {fmtIn(a.effective_at)}); this session continues automatically then.</p>
      </li>
    )
  }

  if (a.state === 'rejected' || a.state === 'expired') {
    const r = a.rerequest
    const wait = r?.after ? fmtIn(r.after) : null
    return (
      <li className="card bad approval requester">
        {head}
        <p>
          {a.state === 'rejected' ? <>Rejected by <strong>{a.decided_by_name ?? a.decided_by}</strong>{a.note ? <> — “{a.note}”</> : null}.</> : 'This request expired before anyone decided it.'}
        </p>
        <Chain chain={a.chain} />
        {r?.can && (
          <>
            <label className="note">Why should this be approved now? (approvers see this)
              <input value={just} maxLength={1000} onChange={(e) => setJust(e.target.value)} disabled={busy} placeholder="Optional justification" />
            </label>
            <div className="row">
              <button className="primary" disabled={busy} onClick={() => void run(() => api.rerequest(a.id, just.trim() || undefined), 'Requested again.', 'Could not request again')}>Request again</button>
              <span className="muted small">{r.used} of {r.max} re-requests used</span>
            </div>
          </>
        )}
        {r && !r.can && (
          <p className="muted small" role="note">
            {wait ? `You can request again in ${wait} (${r.cooldown_s}s cooldown between requests).` : r.reason ? `Cannot request again: ${r.reason}.` : ''}
            {' '}{r.used} of {r.max} re-requests used.
          </p>
        )}
      </li>
    )
  }
  return null
}
