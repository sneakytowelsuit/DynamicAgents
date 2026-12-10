import { useState, type ReactNode } from 'react'
import type { Problem } from '../api/types'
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

/** An RFC 9457 problem: title + detail up front, gate/skill/stage chips, an approvers hint for
 * approval-required, and the raw JSON behind a disclosure. */
export function ProblemBlock({ problem, hidden = [] }: { problem: Problem; hidden?: string[] }) {
  const ap = problem.approvers
  const approvers = ap
    ? [
        ap.roles?.length ? `role ${ap.roles.join(' / ')}` : null,
        ap.min_level ? `level ${ap.min_level}+` : null,
      ]
        .filter(Boolean)
        .join(' or ')
    : ''
  const chips = (
    [
      ['gate', problem.gate],
      ['skill', problem.skill],
      ['stage', problem.stage],
    ] as [string, string | undefined][]
  ).filter((c): c is [string, string] => !!c[1] && !hidden.includes(c[0]))
  return (
    <div className="problem">
      <p>
        <strong>{problem.title ?? problem.type}</strong>
        {problem.detail && <>: {problem.detail}</>}
      </p>
      {chips.length > 0 && (
        <p className="muted small">
          {chips.map(([k, v], i) => <span key={k}>{i > 0 && ' · '}{k} <code>{v}</code></span>)}
          {problem.retryable === true && <> · retryable</>}
        </p>
      )}
      {problem.type.endsWith('approval-required') && approvers && (
        <p className="muted small">Can be approved by: {approvers}{ap?.allow_self ? ' (requester allowed)' : ''}</p>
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
            <span className={`verdict ${tone}`}>{g.verdict}</span> Gate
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
          <p className="muted small">
            {item.skill && <>Skill <code>{item.skill}</code> · </>}
            {item.gate && <>gate <code>{item.gate}</code> · </>}
            {item.approvalId && <>approval <code>{item.approvalId}</code></>}
          </p>
        </Card>
      )
    case 'approval_decided':
      return (
        <Card tone={item.granted ? 'ok' : 'bad'} title={<>Approval {item.granted === null ? 'decided' : item.granted ? 'granted' : 'rejected'}{item.decidedBy && <> by <strong>{item.decidedBy}</strong></>}</>}>
          <p className="muted small">{item.skill && <>Skill <code>{item.skill}</code> · </>}{item.approvalId && <code>{item.approvalId}</code>}</p>
          {item.note && <p>“{item.note}”</p>}
        </Card>
      )
    case 'halted':
      return (
        <Card tone="bad" title="Request halted">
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
