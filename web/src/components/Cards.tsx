import { useState, type ReactNode } from 'react'
import { approverText, fmtTime, problemKind, type Problem } from '../api/types'
import type { ChatItem } from '../state/reducer'

function Card({ tone, title, children }: { tone: string; title: ReactNode; children?: ReactNode }) {
  return (
    <section className={`card ${tone}`}>
      <div className="card-title">{title}</div>
      {children}
    </section>
  )
}

function Reasons({ reasons }: { reasons: string[] }) {
  if (!reasons.length) return null
  return <ul className="reasons">{reasons.map((r, i) => <li key={i}>{r}</li>)}</ul>
}

/** Card title for a gate problem: blocked (never approvable) vs waiting for approval. */
export function problemTitle(p: Problem | undefined): string | null {
  if (!p) return null
  switch (problemKind(p)) {
    case 'blocked': return "Blocked — can't be approved"
    case 'waiting': return 'Waiting for approval'
    case 'system': return 'System problem — not a permissions issue'
    default: return null
  }
}

/** An RFC 9457 problem: detail and next steps up front, required roles/level (blocked) or
 * approvers + approval id (waiting) as chips, and the raw JSON behind a disclosure. */
export function ProblemBlock({ problem, hidden = [] }: { problem: Problem; hidden?: string[] }) {
  const kind = problemKind(problem)
  const approvers = approverText(problem.approvers)
  const req = problem.required
  const needs = [
    ...(req?.roles ?? []).map((r) => `role ${r}`),
    ...(req?.min_level ? [`level ${req.min_level}+`] : []),
  ]
  const chips = (
    [
      ['gate', problem.gate],
      ['skill', problem.skill],
      ['stage', problem.stage],
    ] as [string, string | undefined][]
  ).filter((c): c is [string, string] => !!c[1] && !hidden.includes(c[0]))
  const steps = Array.isArray(problem.next_steps) ? problem.next_steps : []
  const suggest = Array.isArray(problem.suggest) ? problem.suggest.filter((n) => typeof n === 'string') : []
  return (
    <div className="problem">
      <p>
        {kind === 'other' && <strong>{problem.title ?? problem.type}: </strong>}
        {problem.detail ?? (kind === 'other' ? '' : problem.title)}
      </p>
      {steps.map((s, i) => <p key={i} className="next-step">{s}</p>)}
      {suggest.length > 0 && (
        <p className="small chips">Alternative: {suggest.map((n) => <span key={n} className="chip"><code>{n}</code></span>)}</p>
      )}
      {kind === 'blocked' && needs.length > 0 && (
        <p className="small chips">Required: {needs.map((n) => <span key={n} className="chip"><code>{n}</code></span>)}</p>
      )}
      {kind === 'waiting' && (
        <p className="small chips">
          {approvers && <>Can be approved by: <span className="chip">{approvers}</span>{problem.approvers?.allow_self ? ' (requester allowed)' : ''} </>}
          {problem.approval_id && <>approval id <code>{problem.approval_id}</code></>}
        </p>
      )}
      {chips.length > 0 && (
        <p className="muted small">
          {chips.map(([k, v], i) => <span key={k}>{i > 0 && ' · '}{k} <code>{v}</code></span>)}
          {problem.retryable === true && kind !== 'waiting' && <> · retryable</>}
        </p>
      )}
      <details className="problem-raw">
        <summary>Details</summary>
        <pre>{JSON.stringify(problem, null, 2)}</pre>
      </details>
    </div>
  )
}

function ToolRow({ item }: { item: Extract<ChatItem, { kind: 'tool' }> }) {
  const [open, setOpen] = useState(false)
  return (
    <div className={`tool ${item.isError ? 'is-error' : ''}`}>
      <button className="linklike" aria-expanded={open} onClick={() => setOpen(!open)}>
        {open ? '▾' : '▸'} <code>{item.name}</code>
        {item.result === undefined ? <span className="muted"> running…</span> : item.isError ? <span> failed</span> : <span className="muted"> done</span>}
      </button>
      {open && (
        <div className="tool-body">
          {item.input !== undefined && <pre>{JSON.stringify(item.input, null, 2)}</pre>}
          {item.result !== undefined && <pre className="result">{item.result}</pre>}
        </div>
      )}
    </div>
  )
}

export function ChatRow({ item }: { item: ChatItem }) {
  switch (item.kind) {
    case 'user':
      return <div className="msg user"><div className="bubble">{item.text}</div></div>
    case 'system':
      return <div className="sysline">{item.text}</div>
    case 'assistant':
      return <div className="msg assistant"><div className="bubble">{item.text}</div></div>
    case 'tool':
      return <ToolRow item={item} />
    case 'gate': {
      const g = item.data
      const tone = g.verdict === 'allow' ? 'ok' : g.verdict === 'pending' ? 'warn' : 'bad'
      return (
        <Card tone={tone} title={
          <>
            <span className={`verdict ${tone}`}>{g.verdict}</span> {problemTitle(g.problem) ?? 'Gate'}
            {g.skill && <> · skill <code>{g.skill}</code></>} · stage <code>{g.stage}</code>
            {g.halt && <span className="badge bad">halt</span>}
          </>
        }>
          {g.problem ? <ProblemBlock problem={g.problem} hidden={['skill', 'stage']} /> : <Reasons reasons={g.reasons} />}
          {g.outcomes.length > 0 && (
            <ul className="outcomes">
              {g.outcomes.map((o, i) => (
                <li key={i}><code>{o.gate}</code> <span className={`verdict ${o.verdict === 'allow' ? 'ok' : o.verdict === 'pending' ? 'warn' : 'bad'}`}>{o.verdict}</span></li>
              ))}
            </ul>
          )}
        </Card>
      )
    }
    case 'skill_loaded':
      return <Card tone="info" title={<>Skill loaded: <code>{item.skill}</code></>} />
    case 'approval_requested':
      return (
        <Card tone="warn" title="Waiting for approval">
          {item.problem ? <ProblemBlock problem={item.problem} hidden={['skill']} /> : <p>{item.reason}</p>}
          <p className="muted small">It will be decided in the Approvals inbox; this session continues automatically.</p>
          <p className="muted small">
            {item.skill && <>Skill <code>{item.skill}</code> · </>}
            {item.gate && <>gate <code>{item.gate}</code> · </>}
            {item.approvalId && <>approval <code>{item.approvalId}</code></>}
          </p>
        </Card>
      )
    case 'approval_decided':
      return (
        <Card tone={item.granted ? 'ok' : 'bad'} title={<>Approval {item.expired ? 'expired' : item.granted === null ? 'decided' : item.granted ? 'granted' : 'rejected'}{item.decidedBy && <> by <strong>{item.decidedBy}</strong></>}</>}>
          {item.granted && item.effectiveAt !== null && (
            <p>Scheduled: takes effect at {fmtTime(item.effectiveAt)}; the session continues automatically then.</p>
          )}
          <p className="muted small">{item.skill && <>Skill <code>{item.skill}</code> · </>}{item.approvalId && <code>{item.approvalId}</code>}</p>
          {item.note && <p>“{item.note}”</p>}
        </Card>
      )
    case 'halted':
      return (
        <Card tone="bad" title={item.problems.length > 0 && item.problems.every((p) => problemKind(p) === 'blocked') ? "Request blocked — can't be approved" : 'Request halted'}>
          {item.problems.length > 0
            ? item.problems.map((p, i) => <ProblemBlock key={i} problem={p} />)
            : <Reasons reasons={item.reasons} />}
        </Card>
      )
    case 'error':
      return <Card tone="bad" title="Error"><pre className="wrap">{item.message}</pre></Card>
    case 'done': {
      const d = item.data
      const bits = [
        d.halted ? 'halted' : d.interrupted ? 'interrupted' : 'done',
        typeof d.num_turns === 'number' ? `${d.num_turns} turn${d.num_turns === 1 ? '' : 's'}` : null,
        typeof d.cost_usd === 'number' ? `$${d.cost_usd.toFixed(4)}` : null,
        typeof d.duration_ms === 'number' ? `${(d.duration_ms / 1000).toFixed(1)}s` : null,
      ].filter(Boolean)
      return <div className="footer-line">{bits.join(' · ')}</div>
    }
    case 'plan': {
      const d = item.data
      const hidden = d.hidden && typeof d.hidden === 'object' ? Object.entries(d.hidden as Record<string, string>) : []
      const visible = Array.isArray(d.visible) ? (d.visible as string[]) : []
      return (
        <details className="plan">
          <summary>Plan · {visible.length} skill{visible.length === 1 ? '' : 's'} visible{hidden.length ? `, ${hidden.length} hidden` : ''}</summary>
          <pre>{JSON.stringify(d, null, 2)}</pre>
        </details>
      )
    }
  }
}
