import { useCallback, useEffect, useReducer, useRef, useState, type FormEvent } from 'react'
import { ApiError, ProblemError, type Api, type Approval, type PolicyInput, type StreamStatus } from '../api/types'
import { config } from '../config'
import { RequesterCard } from './RequesterCard'
import { chatReducer, initialChatState } from '../state/reducer'
import { ChatRow } from './Cards'
import { toastError, useToast } from './Toasts'

function parseList(s: string): string[] | undefined {
  const l = s.split(',').map((x) => x.trim()).filter(Boolean)
  return l.length ? l : undefined
}

export function ChatView({ api, sessionId }: { api: Api; sessionId: string }) {
  const [state, dispatch] = useReducer(chatReducer, initialChatState)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [status, setStatus] = useState<StreamStatus>('connecting')
  const [prompt, setPrompt] = useState('')
  const [sending, setSending] = useState(false)
  const [policyOpen, setPolicyOpen] = useState(false)
  const [attrs, setAttrs] = useState('')
  const [allow, setAllow] = useState('')
  const [deny, setDeny] = useState('')
  const [policyError, setPolicyError] = useState<string | null>(null)
  const [mine, setMine] = useState<Approval[]>([])
  const toast = useToast()
  const bottom = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const ctl = new AbortController()
    ;(async () => {
      let last: number | null
      try {
        const detail = await api.getSession(sessionId)
        if (ctl.signal.aborted) return
        dispatch({ type: 'history', events: detail.events })
        last = detail.events.reduce<number | null>((m, e) => (m === null || e.seq > m ? e.seq : m), null)
        setLoading(false)
      } catch (e) {
        if (ctl.signal.aborted) return
        setLoadError(e instanceof Error ? e.message : String(e))
        setLoading(false)
        return
      }
      await api.stream(sessionId, last, { onEvent: (event) => dispatch({ type: 'event', event }), onStatus: setStatus }, ctl.signal)
    })()
    return () => ctl.abort()
  }, [api, sessionId])

  // The requester's own approvals: review & send, request again, scheduled grants.
  const loadMine = useCallback(async () => {
    try {
      setMine(await api.sessionApprovals(sessionId))
    } catch {
      /* transient; the next poll retries */
    }
  }, [api, sessionId])
  const approvalEvents = state.items.filter((i) => i.kind === 'approval_requested' || i.kind === 'approval_decided').length
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void loadMine()
  }, [loadMine, approvalEvents])
  useEffect(() => {
    const t = setInterval(() => void loadMine(), config.approvalsPollMs)
    return () => clearInterval(t)
  }, [loadMine])
  // newest approval per (skill, gate) chain that still needs the requester
  const actionable = mine.filter(
    (a) =>
      a.state === 'requested' ||
      (a.state === 'granted' && a.scheduled === true) ||
      ((a.state === 'rejected' || a.state === 'expired') && a.rerequest?.reason !== 'this approval was already requested again'),
  )

  useEffect(() => {
    bottom.current?.scrollIntoView?.({ block: 'end' })
  }, [state.items])

  const running = state.activeRequest !== null || sending

  const submit = useCallback(
    async (e: FormEvent) => {
      e.preventDefault()
      const text = prompt.trim()
      if (!text || running) return
      let policy: PolicyInput | undefined
      if (policyOpen) {
        policy = {}
        const a = parseList(allow), d = parseList(deny)
        if (a) policy.allow_skills = a
        if (d) policy.deny_skills = d
        if (attrs.trim()) {
          try {
            const parsed: unknown = JSON.parse(attrs)
            if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) throw new Error('must be an object')
            policy.client_hints = parsed as Record<string, unknown>
          } catch (err) {
            setPolicyError(`Hints must be a JSON object (${err instanceof Error ? err.message : 'invalid'})`)
            return
          }
        }
        if (Object.keys(policy).length === 0) policy = undefined
      }
      setPolicyError(null)
      setSending(true)
      try {
        const { request_id } = await api.sendMessage(sessionId, text, policy)
        dispatch({ type: 'sent', requestId: request_id, prompt: text })
        setPrompt('')
      } catch (err) {
        if (err instanceof ApiError && err.status === 409 && !(err instanceof ProblemError)) toast('A turn is already running in this session.', 'error')
        else toastError(toast, err, 'Send failed')
      } finally {
        setSending(false)
      }
    },
    [prompt, running, policyOpen, allow, deny, attrs, api, sessionId, toast],
  )

  return (
    <div className="chat">
      <div className="messages" role="log" aria-live="polite" aria-busy={running}>
        {loading && <p className="muted pad">Loading session…</p>}
        {loadError && <p className="inline-error pad" role="alert">{loadError}</p>}
        {!loading && !loadError && state.items.length === 0 && <p className="muted pad">No messages yet. Say something to start.</p>}
        {state.items.map((it) => <ChatRow key={it.id} item={it} />)}
        {running && <div className="muted small pad" role="status">Agent is working…</div>}
        {actionable.length > 0 && (
          <ul className="cards" aria-label="Your approvals">
            {actionable.map((a) => <RequesterCard key={a.id} a={a} api={api} onChanged={() => void loadMine()} />)}
          </ul>
        )}
        <div ref={bottom} />
      </div>
      {status === 'reconnecting' && <div className="banner warn" role="status">Connection lost. Reconnecting…</div>}
      {status === 'closed' && !loading && !loadError && <div className="banner bad" role="status">Live stream closed. Reselect the session to reconnect.</div>}
      <form className="composer" onSubmit={(e) => void submit(e)}>
        <details open={policyOpen} onToggle={(e) => setPolicyOpen((e.currentTarget as HTMLDetailsElement).open)} className="policy">
          <summary>Policy (sent with the next message)</summary>
          <label>allow_skills (comma-separated globs)<input value={allow} onChange={(e) => setAllow(e.target.value)} placeholder="*" /></label>
          <label>deny_skills<input value={deny} onChange={(e) => setDeny(e.target.value)} placeholder="deploy-*" /></label>
          <label>client_hints (JSON, untrusted: never grants access)<textarea rows={2} value={attrs} onChange={(e) => setAttrs(e.target.value)} placeholder='{"on_vpn": false}' /></label>
          {policyError && <p className="inline-error" role="alert">{policyError}</p>}
        </details>
        <div className="row">
          <textarea
            aria-label="Message"
            rows={2}
            value={prompt}
            disabled={running}
            placeholder={running ? 'Waiting for the current turn to finish…' : 'Message the agent (Enter to send, Shift+Enter for newline)'}
            onChange={(e) => setPrompt(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                e.currentTarget.form?.requestSubmit()
              }
            }}
          />
          <button className="primary" type="submit" disabled={running || !prompt.trim()}>Send</button>
        </div>
      </form>
    </div>
  )
}
